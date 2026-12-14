"""Offline, transactional import of curated text skill versions."""
import json
from pathlib import Path

from pydantic import TypeAdapter

from .domain import digest, key
from .errors import KnowledgeError, require
from .skill_contracts import CatalogSkill


def load_catalog(path):
    try:
        return TypeAdapter(list[CatalogSkill]).validate_python(json.loads(Path(path).read_text(encoding='utf-8')))
    except (OSError, ValueError):
        raise KnowledgeError('INVALID_CATALOG', 'Supply a valid UTF-8 JSON array of text skill versions.') from None


def import_catalog(repo, entries):
    require(repo.settings.skills_enabled, 'FEATURE_DISABLED', 'Enable the skills feature for this environment.', 409)
    require(0 < len(entries) <= 1000, 'INVALID_CATALOG', 'Import 1 to 1000 versions in a batch.')
    require(len({(entry.skill_id, entry.version) for entry in entries}) == len(entries),
            'INVALID_CATALOG', 'Each skill version must appear once per batch.')

    def write(tx):
        repo.metadata_lock(tx)
        added = withdrawn = 0
        for entry in entries:
            row = entry.model_dump()
            fingerprint = digest(entry.model_dump(exclude={'state'}))
            version_id = digest([entry.skill_id, entry.version])
            current = tx.run('MATCH (s:KDSkillVersion {id:$id}) RETURN s.fingerprint AS hash,s.state AS state',
                             id=version_id).single()
            if current is None:
                require(entry.state == 'published', 'SKILL_NOT_FOUND', 'Publish a version before withdrawing it.', 404)
                row.update(id=version_id, fingerprint=fingerprint,
                           **{field + '_key': key(row[field]) for field in ('title', 'summary', 'category')})
                tx.run('CREATE (s:KDSkillVersion) SET s=$row', row=row).consume()
                added += 1
                continue
            require(current['hash'] == fingerprint, 'CATALOG_VERSION_CONFLICT',
                    'A published version is immutable. Use a new version for changed content.', 409)
            require(current['state'] != 'withdrawn' or entry.state == 'withdrawn', 'CATALOG_VERSION_WITHDRAWN',
                    'A withdrawn version cannot be republished. Publish a new version.', 409)
            if current['state'] != entry.state:
                tx.run('MATCH (s:KDSkillVersion {id:$id}) SET s.state="withdrawn"', id=version_id).consume()
                withdrawn += 1
        return {'added': added, 'withdrawn': withdrawn, 'unchanged': len(entries) - added - withdrawn}

    return repo.transaction(write)
