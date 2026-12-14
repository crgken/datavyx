"""Build from a clean pushed Git commit; verify/extract only the MCP allowlist."""
import argparse
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile


REQUIRED = {'knowledge-management-demo/mcp_backend/server.py',
            'knowledge-management-demo/mcp_backend/contracts.py',
            'knowledge-management-demo/mcp_backend/neo4j_repository.py',
            'knowledge-management-demo/mcp_backend/__main__.py',
            'knowledge-management-demo/mcp_backend/mutations.py',
            'knowledge-management-demo/mcp_backend/purge_ledger.py',
            'knowledge-management-demo/mcp_backend/erasure.py',
            'knowledge-management-demo/mcp_backend/account_state.py',
            'knowledge-management-demo/mcp_backend/account_close.py',
            'knowledge-management-demo/mcp_backend/retention.py',
            'knowledge-management-demo/mcp_backend/retention_backup.py',
            'knowledge-management-demo/requirements-mcp.lock.txt'}


CATALOGS = {'knowledge-management-demo/fixtures/' + name for name in
            ('skills-pilot.json', 'skills-guided-en.json', 'skills-example-monthly.json')}


def allowed(name):
    p = PurePosixPath(name)
    if str(p) != name or p.is_absolute() or '..' in p.parts or '\\' in name or ':' in name:
        return False
    if name in CATALOGS or name in {'knowledge-management-demo/requirements-mcp.lock.txt',
                                   'knowledge-management-demo/mcp-config.env.example'}:
        return True
    if name.startswith(('knowledge-management-demo/mcp_backend/', 'knowledge-management-demo/tests_mcp/')):
        return p.suffix in {'.py', '.md'}
    if name.startswith('knowledge-management-demo/scripts/mcp_'):
        return p.suffix == '.py'
    if name.startswith('deploy/mcp/') and len(p.parts) == 3:
        return (p.suffix in {'.py', '.sh', '.service', '.conf', '.html'}
                or p.suffix=='.timer' or p.name.endswith('.env.example') or p.name == 'README.md')
    return False


def sha(data): return hashlib.sha256(data).hexdigest()


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], stderr=subprocess.PIPE)


def build(root, remote_ref, output,allow_unrelated_dirty=False):
    commit = git(root, 'rev-parse', 'HEAD').decode().strip()
    if git(root, 'status', '--porcelain').strip():
        if not allow_unrelated_dirty:raise ValueError('The workspace must be clean before locking an artifact.')
        changed=git(root,'diff','HEAD','--name-only','-z').decode('utf-8').split('\0')
        untracked=git(root,'ls-files','--others','--exclude-standard','-z').decode('utf-8').split('\0')
        if any(allowed(name) for name in changed+untracked if name):
            raise ValueError('Runtime changes must be committed; only unrelated local files may remain dirty.')
    if not remote_ref.startswith('origin/') or git(root, 'rev-parse', remote_ref).decode().strip() != commit:
        raise ValueError('The candidate must match its already-pushed origin ref.')
    names = git(root, 'ls-tree', '-r', '--name-only', commit).decode('utf-8').splitlines()
    files = {name: git(root, 'show', f'{commit}:{name}') for name in sorted(names) if allowed(name)}
    if not REQUIRED <= files.keys(): raise ValueError('The commit is missing required MCP files.')
    # Keep operator-imported data separate from runtime files. The shared retention
    # verifier accepts only the original runtime paths, including on older servers.
    catalogs = {name: files.pop(name) for name in sorted(CATALOGS & files.keys())}
    manifest = {'catalogs': {k: {'sha256': sha(v), 'size': len(v)} for k, v in catalogs.items()},
        'format': 1, 'data_contract':3, 'account_closure':1, 'permanent_erasure':False, 'commit': commit, 'runtime': 'python3.12',
        'files': {name: {'sha256': sha(value), 'size': len(value)} for name, value in files.items()}}
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists(): raise ValueError('The artifact already exists; reuse or explicitly choose another path.')
    if catalogs:
        destination = output.with_suffix('.catalogs')
        destination.mkdir()
        for name, content in catalogs.items():
            (destination / PurePosixPath(name).name).write_bytes(content)
    with tarfile.open(output, 'w') as archive:
        for name, value in {'MCP-MANIFEST.json': json.dumps(manifest, sort_keys=True).encode(), **files}.items():
            member = tarfile.TarInfo(name); member.size = len(value); member.mode = 0o644
            archive.addfile(member, io.BytesIO(value))
    return {'commit': commit, 'sha256': sha(output.read_bytes()), 'files': len(files)}


def verify(archive_path, expected_sha, expected_commit):
    if not re.fullmatch('[0-9a-f]{40}', expected_commit): raise ValueError('An exact Git commit is required.')
    if Path(archive_path).stat().st_size > 32*1024*1024: raise ValueError('Artifact size mismatch.')
    data = Path(archive_path).read_bytes()
    if sha(data) != expected_sha: raise ValueError('Artifact checksum mismatch.')
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        members = archive.getmembers()
        names = [m.name for m in members]
        if len(names) > 1000 or len(names) != len(set(names)) or any(not m.isfile() or m.size > 2*1024*1024 for m in members):
            raise ValueError('Duplicate, linked or oversized archive members are forbidden.')
        if 'MCP-MANIFEST.json' not in names: raise ValueError('Manifest missing.')
        manifest = json.load(archive.extractfile('MCP-MANIFEST.json'))
        if manifest.get('format') != 1 or manifest.get('data_contract') != 3 or manifest.get('account_closure') != 1 or manifest.get('commit') != expected_commit or manifest.get('runtime') != 'python3.12':
            raise ValueError('Manifest version or commit mismatch.')
        if manifest.get('permanent_erasure') is not False:
            raise ValueError('This release must not reopen permanent erasure, including during recovery.')
        files = manifest.get('files', {})
        catalogs = manifest.get('catalogs', {})
        if not isinstance(catalogs, dict) or not catalogs.keys() <= CATALOGS or catalogs.keys() & files.keys():
            raise ValueError('Unexpected external catalog names.')
        if not REQUIRED <= files.keys() or set(names) != set(files) | {'MCP-MANIFEST.json'}:
            raise ValueError('Manifest file set mismatch.')
        values = {}
        for name, entry in files.items():
            if not allowed(name): raise ValueError('An archive member is outside the MCP allowlist.')
            value = archive.extractfile(name).read()
            if len(value) != entry['size'] or sha(value) != entry['sha256']: raise ValueError('A member checksum mismatched.')
            values[name] = value
    return manifest, values


def extract(archive_path, expected_sha, expected_commit, target):
    manifest, values = verify(archive_path, expected_sha, expected_commit)
    target = Path(target).resolve()
    if target.exists() and any(target.iterdir()): raise ValueError('Extraction requires an empty immutable release directory.')
    target.mkdir(parents=True, exist_ok=True)
    for name, value in values.items():
        path = target.joinpath(*PurePosixPath(name).parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
    (target/'MCP-MANIFEST.json').write_text(json.dumps(manifest, sort_keys=True), encoding='utf-8')
    return {'status': 'verified_extracted', 'commit': expected_commit, 'files': len(values)}


def verify_installed(target, expected_commit, archive_path=None, expected_sha=None):
    target = Path(target).resolve()
    manifest = json.loads((target/'MCP-MANIFEST.json').read_text(encoding='utf-8'))
    if archive_path is None:
        anchor = json.loads((target/'.mcp-artifact.json').read_text(encoding='utf-8'))
        archive_path, expected_sha = anchor['path'], anchor['sha256']
    trusted, _ = verify(archive_path, expected_sha, expected_commit)
    if manifest != trusted: raise ValueError('Installed manifest differs from the trusted artifact.')
    if manifest.get('commit') != expected_commit or not REQUIRED <= manifest.get('files', {}).keys():
        raise ValueError('Installed release identity mismatch.')
    for name, entry in manifest['files'].items():
        path = target.joinpath(*PurePosixPath(name).parts)
        if not allowed(name) or path.is_symlink() or not path.resolve().is_relative_to(target):
            raise ValueError('Installed member path mismatch.')
        if path.stat().st_size != entry['size'] or sha(path.read_bytes()) != entry['sha256']:
            raise ValueError('Installed release drifted from its manifest.')
    return {'status': 'installed_verified', 'commit': expected_commit, 'files': len(manifest['files'])}


def compare_git(root,ref,archive_path,expected_sha,expected_commit):
    """Documentation-only commits need no new runtime artifact."""
    if not ref.startswith('origin/'):raise ValueError('An explicit pushed reference is required.')
    manifest,_=verify(archive_path,expected_sha,expected_commit)
    reference=git(root,'rev-parse',ref).decode().strip()
    catalogs = manifest.get('catalogs', {})
    for name, entry in catalogs.items():
        path = Path(archive_path).with_suffix('.catalogs') / PurePosixPath(name).name
        if path.is_symlink() or path.stat().st_size != entry['size'] or sha(path.read_bytes()) != entry['sha256']:
            raise ValueError('External catalog differs from the locked manifest.')
    for name,entry in {**manifest['files'], **catalogs}.items():
        content=git(root,'show',f'{reference}:{name}')
        if sha(content)!=entry['sha256']:raise ValueError('Git runtime differs from the verified candidate.')
    current={n for n in git(root,'ls-tree','-r','--name-only',reference).decode().splitlines() if allowed(n)}
    if current != set(manifest['files']) | set(catalogs):raise ValueError('Git runtime file set differs from the verified candidate.')
    return {'status':'runtime_matches_git','candidate_commit':expected_commit,'ref_commit':reference,'files':len(current)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest='operation', required=True)
    pack = subs.add_parser('build'); pack.add_argument('--root', default='.'); pack.add_argument('--remote-ref', required=True); pack.add_argument('--output', required=True)
    pack.add_argument('--allow-unrelated-dirty',action='store_true',help='Preserve unrelated user edits; all runtime paths must still match the pushed commit.')
    for name in ('verify', 'extract'):
        command = subs.add_parser(name); command.add_argument('archive'); command.add_argument('--sha256', required=True); command.add_argument('--commit', required=True)
        if name == 'extract': command.add_argument('--target', required=True)
    installed = subs.add_parser('installed'); installed.add_argument('--target', required=True); installed.add_argument('--commit', required=True)
    installed.add_argument('--archive'); installed.add_argument('--sha256')
    compare=subs.add_parser('compare');compare.add_argument('--root',default='.');compare.add_argument('--ref',required=True)
    compare.add_argument('--archive',required=True);compare.add_argument('--sha256',required=True);compare.add_argument('--commit',required=True)
    args = parser.parse_args()
    try:
        if args.operation == 'build': result = build(args.root, args.remote_ref, args.output,args.allow_unrelated_dirty)
        elif args.operation == 'installed': result = verify_installed(args.target, args.commit, args.archive, args.sha256)
        elif args.operation == 'compare':result=compare_git(args.root,args.ref,args.archive,args.sha256,args.commit)
        elif args.operation == 'extract': result = extract(args.archive, args.sha256, args.commit, args.target)
        else:
            manifest, _ = verify(args.archive, args.sha256, args.commit)
            result = {'status': 'verified', 'commit': manifest['commit'], 'files': len(manifest['files'])}
        print(json.dumps(result)); return 0
    except (ValueError, KeyError, OSError, tarfile.TarError, subprocess.CalledProcessError):
        print(json.dumps({'error': 'Artifact verification/build failed; no release was applied.'})); return 2


if __name__ == '__main__': raise SystemExit(main())
