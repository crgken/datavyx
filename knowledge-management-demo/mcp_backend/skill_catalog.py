"""Offline, versioned publication of reviewed text formats. No user-facing write endpoint."""
import hashlib
import json
from pathlib import Path
import re

from pydantic import TypeAdapter

from .domain import digest, encoded, key
from .errors import KnowledgeError, require
from .skill_contracts import CatalogSkill
from .skill_discovery import words


def read_package(path):
    try:
        path = Path(path)
        require(path.is_file() and not path.is_symlink() and path.suffix == '.json'
                and path.stat().st_size <= 16 * 1024 * 1024, 'INVALID_CATALOG', 'Select one JSON file up to 16 MB.')
        raw = path.read_bytes()
        items = TypeAdapter(list[CatalogSkill]).validate_json(raw)
        return items, hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError):
        raise KnowledgeError('INVALID_CATALOG', 'Supply a valid UTF-8 JSON array of text skill versions.') from None


def load_catalog(path):
    return read_package(path)[0]


# Reject common unsafe content before import. Origin, rights and samples still require editorial review.
UNSAFE = re.compile(r'(?i)(?:-----BEGIN [^\n]*PRIVATE KEY|\b(?:password|api[_ -]?key|client_secret)\s*[:=]\s*\S+|'
                    r'<script\b|```(?:python|sh|bash|js)|\bignore (?:all |the )?(?:previous|system) instructions\b)')


def row_for(entry):
    # V0.3 fingerprints cover only the original immutable fields. The operational
    # visibility, reason and replacement can change without rewriting a definition.
    content = entry.model_dump(exclude={'state', 'listed', 'reason', 'replacement'}, exclude_none=True)
    require(not UNSAFE.search(encoded(content)), 'INVALID_CATALOG', 'Remove unsafe content before review.')
    row = {**content, 'id': digest([entry.skill_id, entry.version]), 'fingerprint': digest(content),
           'state': entry.state, 'listed': entry.listed and entry.state == 'published',
           'reason': entry.reason, 'replacement': entry.replacement}
    row.update({field + '_key': key(row[field]) for field in ('title', 'summary', 'category')})
    if entry.discovery:
        guide = row.pop('discovery')
        row.update(discovery_json=encoded(guide), related=guide['related'], needs=guide['needs'],
                   outcome=guide['outcome'], task_key=key(guide['task']),
                   search_terms=[key(v) for v in guide['aliases'] + guide['scenarios']],
                   avoid_terms=[key(v) for v in guide['avoid']])
        nav = guide.get('navigation')
        if nav:
            paths = nav['paths']
            row.update(areas=[p['area'] for p in paths], outcomes=[p['scenario'] for p in paths],
                       area_keys=[key(p['area']) for p in paths],
                       path_keys=[encoded([key(p['area']), key(p['scenario'])]) for p in paths],
                       trial_question=nav['question'], priority=nav['priority'])
            row['search_terms'].extend(key(p['scenario']) for p in paths)
        fields = [row['title'], row['summary'], guide['task'], *row['search_terms']]
        row['discovery_tokens'] = sorted({token for field in fields for token in words(field).split()})
    return row


def import_catalog(repo, entries, *, preview=False, package_sha=None):
    require(repo.settings.skills_enabled, 'FEATURE_DISABLED', 'Enable the skills feature for this environment.', 409)
    require(0 < len(entries) <= 1000, 'INVALID_CATALOG', 'Import 1 to 1000 versions in a batch.')
    require(len({(e.skill_id, e.version) for e in entries}) == len(entries),
            'INVALID_CATALOG', 'Each skill version must appear once per batch.')
    rows = [row_for(entry) for entry in entries]

    def write(tx):
        if not preview:
            repo.metadata_lock(tx)
        ids = {entry.skill_id for entry in entries}
        for row in rows:
            ids.update(row.get('related', []))
            if row['replacement']:
                ids.add(row['replacement'])
        previous = {r['id']: dict(r) for r in tx.run(
            'MATCH (s:KDSkillVersion) WHERE s.skill_id IN $ids '
            'RETURN s.id AS id, s.skill_id AS skill_id, s.version AS version, s.state AS state, '
            'coalesce(s.listed,true) AS listed, s.reason AS reason, s.replacement AS replacement, '
            's.fingerprint AS fingerprint', ids=sorted(ids))}
        current = {**previous, **{r['id']: r for r in rows}}
        heads = {}
        for r in current.values():
            if heads.get(r['skill_id'], {}).get('version', 0) < r['version']:
                heads[r['skill_id']] = r
        versions = {}
        for r in previous.values():
            versions[r['skill_id']] = max(versions.get(r['skill_id'], 0), r['version'])
        changes, additions, updates = [], [], []
        counts = dict(added=0, upgraded=0, unlisted=0, relisted=0, withdrawn=0, unchanged=0)
        for row in rows:
            old = previous.get(row['id'])
            refs = row.get('related', [])
            sid = row['skill_id']
            require(sid not in refs and len(refs) == len(set(refs)) and all(v in heads for v in refs),
                    'INVALID_REFERENCE', 'Related IDs must exist, be distinct and exclude the format itself.', skill_id=sid)
            replacement = row['replacement']
            if replacement:
                require(replacement != sid and replacement in heads and heads[replacement]['listed']
                        and heads[replacement]['state'] == 'published', 'INVALID_REFERENCE',
                        'Select a different, available replacement.', skill_id=sid)
            if old is None:
                if package_sha and row['fingerprint'] not in LEGACY_FINGERPRINTS:
                    require(row.get('path_keys'), 'INVALID_CATALOG',
                            'New editions need a work area, outcome, trial question and priority.', skill_id=sid)
                require(row['state'] == 'published', 'SKILL_NOT_FOUND', 'Publish a version before withdrawing it.', 404)
                require(row['version'] > versions.get(sid, 0), 'CATALOG_VERSION_CONFLICT',
                        'New versions must advance the current version.', 409, skill_id=sid)
                action = 'upgraded' if sid in versions else 'added'
                additions.append(row)
            else:
                require(old['fingerprint'] == row['fingerprint'], 'CATALOG_VERSION_CONFLICT',
                        'Published content is immutable. Use a new version.', 409, skill_id=sid)
                require(old['state'] != 'withdrawn' or row['state'] == 'withdrawn', 'CATALOG_VERSION_WITHDRAWN',
                        'Withdrawn versions cannot be republished.', 409, skill_id=sid)
                if all(old[k] == row[k] for k in ('state', 'listed', 'reason', 'replacement')):
                    action = 'unchanged'
                else:
                    action = ('withdrawn' if row['state'] == 'withdrawn' else
                              'relisted' if row['listed'] else 'unlisted')
                    updates.append(row)
            counts[action] += 1
            changes.append({'skill_id': sid, 'version': row['version'], 'action': action})
        if not preview:
            if additions:
                tx.run('UNWIND $rows AS row CREATE (s:KDSkillVersion) SET s=row', rows=additions).consume()
            if updates:
                tx.run('UNWIND $rows AS row MATCH (s:KDSkillVersion {id:row.id}) '
                       'SET s.state=row.state,s.listed=row.listed,s.reason=row.reason,s.replacement=row.replacement',
                       rows=updates).consume()
            if package_sha and (additions or updates):
                tx.run('CREATE (:KDSkillPublication {sha256:$sha,applied_at:datetime(),changes:$changes})',
                       sha=package_sha, changes=encoded(changes)).consume()
        return {**counts, 'new_skills': counts['added'], 'added': len(additions), 'preview': preview, 'changes': changes, 'sha256': package_sha}

    return repo.transaction(write)


# Grandfather only the immutable definitions in the V0.3 starter file. The file is
# distributed separately and cannot be trusted just because of its name.
LEGACY_FINGERPRINTS = {
    '291e75b33a19fbf50d5593327ef2d0330ce6c3844aa6756fff24c3187966703b',
    '1c951e1c9253b8b45dbb17aedb212db7439274eb5aa122a2f4bcba9fb3364a3c',
    'ccfcd4271f1e6347084cd2f919516b25cc86165faca4423e90936de767278a56',
}


def publish_file(repo, path, *, preview=False, expected_sha=None):
    entries, sha = read_package(path)
    require(preview or expected_sha == sha, 'PACKAGE_MISMATCH',
            'Preview first and supply the reviewed SHA-256.')
    for entry in entries:
        require(entry.discovery or row_for(entry)['fingerprint'] in LEGACY_FINGERPRINTS or entry.state == 'withdrawn',
                'INVALID_CATALOG', 'New packs require discovery metadata and editorial review.')
        require((entry.state == 'published' and entry.listed) or entry.reason,
                'INVALID_CATALOG', 'Explain an unlisting or withdrawal.')
    return import_catalog(repo, entries, preview=preview, package_sha=sha)
