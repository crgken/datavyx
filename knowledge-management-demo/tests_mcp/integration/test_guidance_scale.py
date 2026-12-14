"""Synthetic catalog scaling exercise. Excludes model and remote client latency."""
from pathlib import Path
from statistics import median
from time import perf_counter
import unittest
from uuid import uuid4

from mcp_backend.domain import encoded
from mcp_backend.skill_catalog import import_catalog, load_catalog
from mcp_backend.skill_contracts import ListSkills
from mcp_backend.skills import Skills
from tests_mcp.support import cleanup, Repository, test_settings, workspace


class GuidanceScaleTests(unittest.TestCase):
    def test_catalog_paging_and_response_size(self):
        repo = Repository(test_settings(skills_enabled=True, guidance_enabled=True))
        self.addCleanup(repo.close)
        repo.migrate()
        scope = workspace(repo)
        self.addCleanup(cleanup, repo, scope)
        repo.transaction(lambda tx: tx.run(
            'MATCH (w:KDWorkspace {id:$d}) SET w.owner_actor=$actor',
            d=scope.dataset, actor=scope.actor).consume())
        category = 'Benchmark-' + uuid4().hex[:12]
        entries = load_catalog(Path(__file__).resolve().parents[2] / 'fixtures' / 'skills-guided-en.json')
        rows = []
        for n in range(1000):
            entry = entries[n % len(entries)].model_copy(deep=True)
            entry.skill_id = f'{category.lower()}-{n:04}'
            entry.title += f' {n:04}'
            entry.category = category
            entry.discovery.related = []
            rows.append(entry)
        self.addCleanup(repo.transaction, lambda tx: tx.run(
            'MATCH (s:KDSkillVersion {category:$c}) DELETE s', c=category).consume())
        service = Skills(repo)

        def page(offset):
            return service.list_skills(scope, ListSkills(library='public', text='call recap',
                category=category, recommend=True, limit=5, offset=offset))

        for count, batch in ((100, rows[:100]), (1000, rows[100:])):
            self.assertEqual(import_catalog(repo, batch)['added'], len(batch))
            expected = page(0)
            self.assertEqual(expected['next_offset'], 5)
            two = expected['rows'] + page(5)['rows']
            self.assertEqual([r['skill_id'] for r in two], [r.skill_id for r in rows[:80:8]])
            times = []
            for _ in range(5):
                start = perf_counter()
                result = page(0)
                times.append(round((perf_counter() - start) * 1000, 1))
                self.assertEqual(result, expected)
            size = len(encoded(result).encode())
            self.assertLess(size, 8192)
            print('Catalog benchmark', count, 'median_ms', median(times), 'bytes', size, 'samples_ms', times)
