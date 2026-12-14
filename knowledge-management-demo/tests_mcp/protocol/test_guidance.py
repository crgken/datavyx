"""End-to-end MCP tests against the isolated database, with synthetic identities only."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from mcp import Client

from mcp_backend.errors import KnowledgeError
from mcp_backend.skill_catalog import load_catalog, publish_file
from tests_mcp.unit.test_guidance import TASKS, VAGUE, UNRELATED
from tests_mcp.protocol.test_http import AuthenticatedTransport, HTTPFixture

FIXTURES = Path(__file__).resolve().parents[2] / 'fixtures'


class GuidanceTests(HTTPFixture):
    skills_enabled = True
    guidance_enabled = True

    def setUp(self):
        super().setUp()
        self.repo.transaction(lambda tx: tx.run(
            'MATCH (w:KDWorkspace {id:$id}) SET w.owner_actor=$actor',
            id=self.scope.dataset, actor=self.identity.actor).consume())
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'review.json'
        suffix = '-' + uuid4().hex[:10]
        self.category = 'Synthetic' + suffix
        self.pack = load_catalog(FIXTURES / 'skills-guided-en.json')
        self.ninth, = load_catalog(FIXTURES / 'skills-example-monthly.json')
        self.ids, self.hashes = [], []
        for e in [*self.pack, self.ninth]:
            e.category = self.category
            e.skill_id += suffix
            self.ids.append(e.skill_id)
            e.discovery.related = [v + suffix for v in e.discovery.related]
        self.addCleanup(self.repo.transaction, lambda tx: tx.run(
            'MATCH (s:KDSkillVersion) WHERE s.skill_id IN $ids DELETE s', ids=self.ids).consume())
        self.addCleanup(self.repo.transaction, lambda tx: tx.run(
            'MATCH (s:KDSkillPublication) WHERE s.sha256 IN $hashes DELETE s', hashes=self.hashes).consume())

    def publish(self, entries, preview_only=False):
        self.path.write_text(json.dumps([e.model_dump(exclude_none=True) for e in entries]), encoding='utf-8')
        report = publish_file(self.repo, self.path, preview=True)
        if preview_only:
            return report
        self.hashes.append(report['sha256'])
        result = publish_file(self.repo, self.path, expected_sha=report['sha256'])
        self.assertEqual(report['changes'], result['changes'])
        return result

    def client(self, **claims):
        token = self.token(scope='knowledge:read knowledge:record knowledge:update', **claims)
        return Client(AuthenticatedTransport(self.settings.resource_url, token), cache=None)

    async def call(self, client, name, **args):
        if name == 'list_skills' and args.get('library') == 'public':
            args.setdefault('category', self.category)
        response = await client.call_tool(name, args)
        self.assertFalse(response.is_error, response.structured_content)
        return response.structured_content

    def test_legacy_pin_matches_current_aliases_and_isolates_settings(self):
        item = self.pack[0]
        old = next(e for e in load_catalog(FIXTURES / 'skills-pilot.json') if e.title == item.title)
        old.skill_id = item.skill_id
        old.category = self.category
        from mcp_backend.skill_catalog import import_catalog
        import_catalog(self.repo, [old])
        args = dict(library='public', recommend=True, text='call recap')

        async def run():
            async with self.client() as c:
                saved = await self.call(c, 'add_skill', public_skill_id=item.skill_id, public_version=old.version,
                                        request_id='pin-older-version', add_to_assistant=True)
                self.assertEqual(self.publish(self.pack)['upgraded'], 1)
                first = (await self.call(c, 'list_skills', **args))['rows'][0]
                self.assertEqual(first['skill_id'], saved['skill_id'])
                self.assertEqual(first['public_version'], old.version)
                self.assertEqual((await self.call(c, 'get_skill', skill_id=first['skill_id']))['instructions'],
                                 old.instructions)
                await self.call(c, 'configure_assistant', request_id='mute-user-a',
                                expected_version=saved['assistant_version'], suggestions_enabled=False)
            subject = 'auth0|synthetic-other-' + uuid4().hex
            dataset = 'personal:' + self.auth.authenticate('Bearer ' + self.token(sub=subject)).actor
            self.addCleanup(self.repo.transaction, lambda tx: tx.run(
                'MATCH (n) WHERE n.dataset=$d OR (n:KDData AND n.id=$d) DETACH DELETE n', d=dataset).consume())
            async with self.client(sub=subject) as c:
                self.assertTrue((await self.call(c, 'get_assistant'))['suggestions_enabled'])
                self.assertEqual((await self.call(c, 'list_skills', **args))['rows'][0]['skill_id'], item.skill_id)
                self.assertTrue((await c.call_tool('get_skill', {'skill_id': saved['skill_id']})).is_error)
        asyncio.run(run())

    def test_live_pack_and_retirement(self):
        self.assertEqual(self.publish(self.pack, True)['added'], 9)
        with self.assertRaises(KnowledgeError):
            publish_file(self.repo, self.path, expected_sha='a' * 64)
        self.assertEqual(self.publish(self.pack)['added'], 9)
        self.assertEqual(self.publish(self.pack)['unchanged'], 9)
        item = self.ninth
        sid = item.skill_id
        broken = self.pack[0].model_copy(update={'summary': 'Unversioned edit'})
        with self.assertRaises(KnowledgeError):
            self.publish([item, broken])
        args = dict(library='public', recommend=True, text=item.title)

        async def run():
            async with self.client() as c:
                async def ids():
                    return [r['skill_id'] for r in (await self.call(c, 'list_skills', **args))['rows']]
                self.assertNotIn(sid, await ids())
                self.assertEqual(self.publish([item])['new_skills'], 1)
                self.assertIn(sid, await ids())
                detail = await self.call(c, 'get_skill', library='public', skill_id=sid)
                self.assertEqual(detail['example_input'], item.discovery.example_input)
                saved = await self.call(c, 'add_skill', public_skill_id=sid, public_version=item.version,
                                        request_id='add-monthly', add_to_assistant=True)
                private = saved['skill_id']
                self.assertIn(private, await ids())
                item.listed = False
                item.reason = 'Editorial hold'
                self.assertEqual(self.publish([item])['unlisted'], 1)
                self.assertNotIn(private, await ids())
                self.assertNotIn(sid, await ids())
                self.assertEqual((await self.call(c, 'get_skill', skill_id=private))['instructions'], item.instructions)
                item.listed = True
                item.reason = None
                self.assertEqual(self.publish([item])['relisted'], 1)
                item.state = 'withdrawn'
                item.reason = 'Rights expired'
                item.replacement = item.discovery.related[0]
                self.assertEqual(self.publish([item])['withdrawn'], 1)
                row, = (await self.call(c, 'get_assistant'))['skills']
                self.assertFalse(row['available'])
                self.assertEqual(row['replacement'], item.replacement)
                self.assertTrue((await c.call_tool('get_skill', {'skill_id': private})).is_error)
                item.state = 'published'
                with self.assertRaises(KnowledgeError):
                    self.publish([item])
        asyncio.run(run())

    def test_english_discovery_trial_preferences_and_dismissal(self):
        self.publish(self.pack)
        item = next(e for e in self.pack if e.title == 'Meeting Notes')
        sid = item.skill_id
        args = dict(recommend=True, text='Can you recap the conversation from our client calls?', library='public')
        rule = 'Lead with decisions I need to make.'

        async def run():
            async with self.client() as c:
                initial = await self.call(c, 'get_assistant')
                self.assertEqual(initial['workspace_id'], self.scope.dataset)
                ask = await self.call(c, 'list_skills', library='public', recommend=True)
                self.assertEqual(ask['guidance'], 'ask')
                page = await self.call(c, 'list_skills', **args)
                self.assertEqual(page['rows'][0]['skill_id'], sid)
                self.assertNotIn('instructions', str(page))
                skip = await self.call(c, 'list_skills', exclude=[sid], **args)
                self.assertNotIn(sid, str(skip))
                trial = await self.call(c, 'get_skill', library='public', skill_id=sid)
                self.assertEqual(trial['instructions'], item.instructions)
                self.assertEqual(initial, await self.call(c, 'get_assistant'))
                self.assertEqual((await self.call(c, 'list_skills'))['rows'], [])
                related = await self.call(c, 'list_skills', library='public', recommend=True, related_to=sid)
                one, = related['rows']
                self.assertIn(one['skill_id'], item.discovery.related)
                saved = await self.call(c, 'add_skill', public_skill_id=sid, public_version=item.version,
                                        request_id='save-meeting', add_to_assistant=True)
                private = saved['skill_id']
                edit = await self.call(c, 'update_skill', request_id='personal-rule', skill_id=private,
                                       expected_version=saved['skill_version'], add_rule={'text': rule, 'source_text': rule})
                muted = await self.call(c, 'configure_assistant', request_id='dismiss-single', dismiss=sid,
                                        expected_version=saved['assistant_version'])
            async with self.client() as c:
                self.assertNotIn(private, str(await self.call(c, 'list_skills', **args)))
                detail = await self.call(c, 'get_skill', library='assistant', title=item.title)
                self.assertEqual(detail['personal_rules'], [rule])
                self.assertEqual(detail['instructions'], item.instructions)
                off = await self.call(c, 'configure_assistant', request_id='mute-all', suggestions_enabled=False,
                                      reconsider=sid, expected_version=muted['assistant_version'])
                self.assertEqual((await self.call(c, 'list_skills', **args))['guidance'], 'off')
                await self.call(c, 'configure_assistant', request_id='enable-again', suggestions_enabled=True,
                                expected_version=off['assistant_version'])
                self.assertEqual((await self.call(c, 'list_skills', **args))['rows'][0]['skill_id'], private)
                await self.call(c, 'update_skill', request_id='reset-rules', skill_id=private,
                                expected_version=edit['skill_version'], reset_rules=True)
                self.assertEqual((await self.call(c, 'get_skill', skill_id=private))['personal_rules'], [])
        asyncio.run(run())

    def test_two_questions_then_trial_or_skip(self):
        self.publish(self.pack)
        args = dict(library='public', recommend=True)
        meeting = 'Meetings & Follow-ups'
        task = 'Organize tasks, owners and deadlines'

        async def run():
            async with self.client() as c:
                before = await self.call(c, 'get_assistant')
                # Reproduce the actual V0.4 request, including the broad text and no intent hint.
                area = await self.call(c, 'list_skills', text='What could save me time at work?', **args)
                self.assertEqual(area['stage'], 'area')
                self.assertEqual(area['guidance'], 'ask')
                self.assertEqual(len(area['choices']), 4)
                self.assertIn(meeting, area['choices'])
                self.assertEqual(area['rows'], [])
                scenario = await self.call(c, 'list_skills', intent='explore', area=meeting, clarifications=1, **args)
                self.assertEqual(scenario['stage'], 'scenario')
                for fields in ({'intent': 'explore'}, {}):
                    topic = await self.call(c, 'list_skills', text='I have too many meetings.', **args, **fields)
                    self.assertEqual(topic['area'], meeting)
                    self.assertEqual(topic['choices'], scenario['choices'])
                mixed = await self.call(c, 'list_skills', intent='explore', text='Meetings and reports', **args)
                self.assertEqual(mixed['stage'], 'area')
                self.assertIn(task, scenario['choices'])
                self.assertEqual(scenario['rows'], [])
                chosen = await self.call(c, 'list_skills', area=meeting, scenario=task, clarifications=2, **args)
                one, = chosen['rows']
                self.assertEqual(one['title'], 'Action Item Tracker')
                self.assertTrue(one['trial_question'])
                self.assertIsNone(chosen.get('next_offset'))
                detail = await self.call(c, 'get_skill', library=one['library'], skill_id=one['skill_id'],
                                         version=one['version'])
                self.assertIn('Use a sample', detail['trial_choices'])
                self.assertIn('Add to My Assistant', detail['after_trial'])
                self.assertTrue(detail['example_output'])
                end = await self.call(c, 'list_skills', intent='explore', clarifications=2, **args)
                self.assertEqual(end['guidance'], 'examples')
                self.assertEqual(len(end['rows']), 2)
                self.assertIsNone(end.get('question'))
                self.assertEqual(before, await self.call(c, 'get_assistant'))
                self.assertFalse((await self.call(c, 'list_skills'))['rows'])
                # Refusing a choice must remove it from subsequent menus, even after a fresh query.
                suppressed = await self.call(c, 'list_skills', area=meeting, exclude=[one['skill_id']], **args)
                self.assertNotIn(task, suppressed['choices'])
                empty = await self.call(c, 'list_skills', exclude=self.ids, **args)
                self.assertEqual(empty['guidance'], 'no_match')
                explicit = await self.call(c, 'list_skills', library='public')
                self.assertEqual(len(explicit['rows']), 9)
                self.assertFalse(explicit.get('guidance'))
        asyncio.run(run())

    def test_english_guided_requests_with_caller_intent(self):
        self.publish(self.pack)
        args = dict(library='public', recommend=True)
        async def run():
            async with self.client() as c:
                for text in VAGUE:
                    result = await self.call(c, 'list_skills', intent='explore', text=text, **args)
                    self.assertEqual(result['guidance'], 'ask', text)
                    self.assertFalse(result['rows'])
                misses = []
                for text, expected in TASKS:
                    page = await self.call(c, 'list_skills', intent='task', text=text, **args)
                    if len(page['rows']) != 1 or not page['rows'][0]['skill_id'].startswith(expected + '-'):
                        misses.append(text)
                print('Guided MCP with caller intent:', 40 - len(misses), '/ 40 clear, 20 / 20 exploratory')
                self.assertLessEqual(len(misses), 4, misses)
                for text in UNRELATED:
                    page = await self.call(c, 'list_skills', intent='task', text=text, **args)
                    self.assertEqual(page['guidance'], 'no_match', text)
                    self.assertFalse(page['rows'])
                    self.assertFalse(page['choices'])
        asyncio.run(run())

    def test_shortcut_priority_and_personalization(self):
        self.publish(self.pack)
        item = self.pack[0]
        args = dict(library='public', recommend=True, text='call recap', intent='task')

        async def run():
            async with self.client() as c:
                saved = await self.call(c, 'add_skill', public_skill_id=item.skill_id, public_version=item.version,
                                        request_id='choose-meeting', add_to_assistant=True)
                row, = (await self.call(c, 'list_skills', **args))['rows']
                self.assertTrue(row['in_assistant'])
                self.assertEqual(row['skill_id'], saved['skill_id'])
                trial = await self.call(c, 'get_skill', library='assistant', skill_id=saved['skill_id'])
                self.assertEqual(trial['after_trial'], ['Customize this format'])
                await self.call(c, 'configure_assistant', request_id='remove-shortcut', skill_ids=[],
                                expected_version=saved['assistant_version'])
                row, = (await self.call(c, 'list_skills', **args))['rows']
                self.assertFalse(row['in_assistant'])
                self.assertEqual(row['library'], 'personal')
                await self.call(c, 'update_skill', request_id='pause-meeting', skill_id=saved['skill_id'],
                                expected_version=saved['skill_version'], enabled=False)
                page = await self.call(c, 'list_skills', library='public', recommend=True, area='Meetings & Follow-ups')
                self.assertNotIn('Summarize decisions and open questions', page['choices'])
                self.assertNotIn(item.skill_id, str(await self.call(c, 'list_skills', **args)))
        asyncio.run(run())

    def test_catalog_extension_changes_live_choices_without_restart(self):
        self.publish(self.pack)
        monthly = self.ninth
        area = monthly.discovery.navigation.paths[0].area
        scenario = monthly.discovery.navigation.paths[0].scenario
        args = dict(library='public', recommend=True, area=area)

        async def run():
            async with self.client() as c:
                async def choices():
                    return (await self.call(c, 'list_skills', **args))['choices']
                self.assertNotIn(scenario, await choices())
                invalid = monthly.model_copy(deep=True)
                invalid.discovery.navigation = None
                with self.assertRaises(KnowledgeError):
                    self.publish([invalid])
                self.assertEqual(self.publish([monthly])['added'], 1)
                self.assertIn(scenario, await choices())
                match = await self.call(c, 'list_skills', scenario=scenario, **args)
                self.assertEqual([r['skill_id'] for r in match['rows']], [monthly.skill_id])
                monthly.listed = False
                monthly.reason = 'Paused for review'
                self.publish([monthly])
                self.assertNotIn(scenario, await choices())
                self.assertEqual((await self.call(c, 'list_skills', scenario=scenario, **args))['guidance'], 'no_match')
        asyncio.run(run())

    def test_competing_matches_prefer_assistant_before_collection(self):
        # Both formats have the same alias. A saved shortcut wins at the same relevance.
        left, right = self.pack[:2]
        for item in (left, right):
            item.discovery.aliases.append('team digest')
        self.publish(self.pack)
        async def run():
            async with self.client() as c:
                one = await self.call(c, 'add_skill', request_id='first-digest', public_skill_id=left.skill_id,
                                      public_version=left.version)
                args = dict(library='public', recommend=True, text='team digest', intent='task')
                page = await self.call(c, 'list_skills', **args)
                self.assertEqual(page['rows'][0]['skill_id'], one['skill_id'])
                two = await self.call(c, 'add_skill', request_id='second-digest', public_skill_id=right.skill_id,
                                      public_version=right.version, add_to_assistant=True)
                page = await self.call(c, 'list_skills', **args)
                self.assertEqual([r['skill_id'] for r in page['rows']], [two['skill_id']])
                muted = await self.call(c, 'configure_assistant', request_id='mute-digest',
                                        expected_version=two['assistant_version'], dismiss=right.skill_id)
                page = await self.call(c, 'list_skills', **args)
                self.assertEqual(page['rows'][0]['skill_id'], one['skill_id'])
                await self.call(c, 'configure_assistant', request_id='pause-discovery',
                                expected_version=muted['assistant_version'], suggestions_enabled=False)
                result = await self.call(c, 'list_skills', library='public', recommend=True, intent='explore')
                self.assertEqual(result['guidance'], 'off')
                self.assertFalse(result['choices'])
                self.assertEqual((await self.call(c, 'get_skill', skill_id=two['skill_id']))['instructions'],
                                 right.instructions)
        asyncio.run(run())
