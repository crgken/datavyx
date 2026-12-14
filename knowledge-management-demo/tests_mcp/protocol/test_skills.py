import asyncio
from pathlib import Path
from uuid import uuid4

from mcp import Client

from mcp_backend.skill_catalog import import_catalog, load_catalog
from mcp_backend.skill_contracts import CatalogSkill, SKILL_INPUTS
from mcp_backend.server import TOOL_INPUTS
from tests_mcp.protocol.test_http import AuthenticatedTransport, HTTPFixture
from tests_mcp.support import cleanup, workspace


class SkillsProtocolTests(HTTPFixture):
    skills_enabled = True

    def test_english_starters_and_preferences_across_fresh_sessions(self):
        catalog = load_catalog(Path(__file__).resolve().parents[2] / 'fixtures' / 'skills-pilot.json')
        self.assertEqual({item.title for item in catalog}, {'Meeting Notes', 'Weekly Reports', 'Release Review'})
        for item in catalog:
            self.assertEqual(item.category, 'Work')
            self.assertNotRegex(item.model_dump_json(), r'[\u3400-\u9fff]')
        # Give the fixtures unique IDs so cleanup cannot touch another test's versions.
        suffix = uuid4().hex
        entries = [item.model_copy(update={'skill_id': item.skill_id + '-' + suffix}) for item in catalog]
        self.addCleanup(self.repo.transaction, lambda tx: tx.run(
            'MATCH (s:KDSkillVersion) WHERE s.skill_id IN $ids DELETE s',
            ids=[item.skill_id for item in entries]).consume())
        self.assertEqual(import_catalog(self.repo, entries)['added'], 3)
        self.assertEqual(import_catalog(self.repo, entries)['unchanged'], 3)
        subject = 'auth0|synthetic-english-' + suffix
        token = self.token(sub=subject, scope='knowledge:read knowledge:record knowledge:update')
        dataset = 'personal:' + self.auth.authenticate('Bearer ' + token).actor
        self.addCleanup(self.repo.transaction, lambda tx: tx.run(
            'MATCH (n) WHERE n.dataset=$d OR (n:KDData AND n.id=$d) DETACH DELETE n', d=dataset).consume())
        formats = {
            'Meeting Notes': 'Lead with decisions I need to make. Include an owner and a deadline for each task.',
            'Weekly Reports': 'Use Done, Blocked and Next, in that order.',
        }
        general = 'Use short sentences.'

        async def call(client, name, **args):
            result = await client.call_tool(name, args)
            self.assertFalse(result.is_error, result.structured_content)
            return result.structured_content

        async def run():
            async with Client(AuthenticatedTransport(self.settings.resource_url, token), cache=None) as client:
                initial = await call(client, 'get_assistant')
                disabled = await call(client, 'list_skills', library='public', recommend=True, text='meeting')
                self.assertEqual(disabled['guidance'], 'off')
                self.assertEqual(initial['name'], 'My Assistant')
                self.assertEqual(initial['workspace_id'], dataset)
                self.assertEqual(initial['skills'], [])
                for title, rule in formats.items():
                    page = await call(client, 'list_skills', library='public', text=title.lower(), category='work')
                    chosen = next(item for item in page['rows'] if item['skill_id'].endswith(suffix))
                    saved = await call(client, 'add_skill', request_id='choose-' + chosen['skill_id'],
                                       public_skill_id=chosen['skill_id'], public_version=chosen['version'],
                                       add_to_assistant=True)
                    await call(client, 'update_skill', skill_id=saved['skill_id'], expected_version=saved['skill_version'],
                               request_id='personalize-' + chosen['skill_id'], add_rule={'text': rule, 'source_text': rule})
                await call(client, 'configure_assistant', request_id='save-general-rule',
                           expected_version=saved['assistant_version'], add_rule={'text': general, 'source_text': general})
                await call(client, 'add_skill', request_id='save-private-format', title='Client Follow-up',
                           summary='Draft a recap.', instructions='Keep the message under 100 words.')

            async with Client(AuthenticatedTransport(self.settings.resource_url, token), cache=None) as client:
                assistant = await call(client, 'get_assistant')
                self.assertEqual(assistant['rules'], [general])
                self.assertEqual([s['title'] for s in assistant['skills']], list(formats))
                for title, rule in formats.items():
                    loaded = await call(client, 'get_skill', library='assistant', title=title.upper())
                    self.assertEqual(loaded['personal_rules'], [rule])
                    original = next(item for item in entries if item.title == title)
                    self.assertEqual(loaded['instructions'], original.instructions)
                    self.assertEqual(loaded['skill']['public_version'], original.version)
                    self.assertIsNone(loaded['rule_sources'])
                private = await call(client, 'get_skill', title='Client Follow-up')
                self.assertEqual(private['skill']['category'], 'Custom')
                review = next(item for item in entries if item.title == 'Release Review')
                public = await call(client, 'get_skill', library='public', skill_id=review.skill_id)
                self.assertIn('Production release unconfirmed', public['instructions'])
                self.assertEqual(public['personal_rules'], [])
                self.assertEqual((await call(client, 'get_context'))['workspace_id'], dataset)

        asyncio.run(run())

    def test_legacy_default_is_preserved_when_a_private_skill_workspace_is_created(self):
        token = self.token(sub='auth0|synthetic-legacy-skills-' + uuid4().hex)
        identity = self.auth.authenticate('Bearer ' + token)
        self.repo.transaction(lambda tx: tx.run(
            'MATCH (m:KDWorkspaceMember {workspace_id:$d}) SET m.actor=$actor',
            d=self.scope.dataset, actor=identity.actor).consume())
        skills_dataset = 'personal-skills:' + identity.actor
        self.addCleanup(self.repo.transaction, lambda tx: tx.run(
            'MATCH (n) WHERE n.dataset=$d OR (n:KDData AND n.id=$d) DETACH DELETE n',
            d=skills_dataset).consume())

        async def run():
            async with Client(AuthenticatedTransport(self.settings.resource_url, token), cache=None) as client:
                assistant = await client.call_tool('get_assistant', {})
                self.assertFalse(assistant.is_error, assistant.structured_content)
                self.assertEqual(assistant.structured_content['workspace_id'], skills_dataset)
                context = await client.call_tool('get_context', {})
                self.assertFalse(context.is_error, context.structured_content)
                self.assertEqual(context.structured_content['workspace_id'], self.scope.workspace_id)

        asyncio.run(run())

    def test_two_users_get_distinct_assistant_rules_in_fresh_mcp_sessions(self):
        first = self.scope
        first_token = self.token(sub='auth0|synthetic-skill-owner-' + uuid4().hex,
                                 scope='knowledge:read knowledge:record knowledge:update')
        other_token = self.token(sub='auth0|synthetic-skill-peer-' + uuid4().hex,
                                 scope='knowledge:read knowledge:record knowledge:update')
        peer = workspace(self.repo)
        self.addCleanup(cleanup, self.repo, peer)
        peer_identity = self.auth.authenticate('Bearer ' + other_token)
        first_identity = self.auth.authenticate('Bearer ' + first_token)
        for dataset, actor in ((first.dataset, first_identity.actor), (peer.dataset, peer_identity.actor)):
            self.repo.transaction(lambda tx: tx.run(
                'MATCH (w:KDWorkspace {id:$d}),(m:KDWorkspaceMember {workspace_id:$d}) '
                'SET w.owner_actor=$actor,m.actor=$actor', d=dataset, actor=actor).consume())

        skill_id = 'weekly-test-' + uuid4().hex
        title = '试用周报 ' + skill_id[-12:]
        catalog = CatalogSkill(skill_id=skill_id, version=1, title=title, summary='根据材料整理周报',
                               category='试点', instructions='说明本周进展和下周计划。', origin='Synthetic fixture',
                               license='Test', attribution='Datavyx integration test')
        second = catalog.model_copy(update={'skill_id': skill_id + '-notes', 'title': title + ' 会议'})
        self.addCleanup(self.repo.transaction, lambda tx: tx.run(
            'MATCH (s:KDSkillVersion) WHERE s.skill_id IN $ids DELETE s', ids=[skill_id, second.skill_id]).consume())
        self.assertEqual(import_catalog(self.repo, [catalog, second])['added'], 2)
        self.assertEqual(import_catalog(self.repo, [catalog])['unchanged'], 1)

        async def call(client, name, args):
            result = await client.call_tool(name, args)
            self.assertFalse(result.is_error, result.structured_content)
            return result.structured_content

        async def setup(token, rule):
            async with Client(AuthenticatedTransport(self.settings.resource_url, token), cache=None) as client:
                listed = await client.list_tools()
                tools = {tool.name: tool for tool in listed.tools}
                self.assertEqual(set(tools), set(TOOL_INPUTS) | set(SKILL_INPUTS))
                self.assertTrue(tools['get_assistant'].annotations.read_only_hint)
                self.assertTrue(tools['update_skill'].annotations.destructive_hint)
                self.assertTrue(tools['configure_assistant'].annotations.destructive_hint)
                public = await call(client, 'list_skills', {'library': 'public', 'text': title, 'limit': 1})
                self.assertEqual(public['rows'][0]['skill_id'], skill_id)
                self.assertNotIn('instructions', public['rows'][0])
                last = await call(client, 'list_skills', {'library': 'public', 'text': title, 'limit': 1,
                                  'offset': public['next_offset']})
                self.assertEqual(last['rows'][0]['skill_id'], second.skill_id)
                self.assertIsNone(last['next_offset'])
                request = {'public_skill_id': skill_id, 'public_version': 1,
                           'add_to_assistant': True, 'request_id': 'select-weekly-v1'}
                saved = await call(client, 'add_skill', request)
                self.assertEqual(saved['assistant_version'], 1)
                self.assertTrue((await call(client, 'add_skill', request))['idempotent'])
                self.assertEqual((await call(client, 'add_skill', {**request, 'request_id': 'repeat-weekly-v1'}))['status'],
                                 'noop')
                await call(client, 'update_skill', {'request_id': 'save-private-rule',
                           'skill_id': saved['skill_id'], 'expected_version': 1,
                           'add_rule': {'text': rule, 'source_text': f'以后{rule}'}})
                receipt = await call(client, 'get_receipt',
                                     {'request_id': request['request_id'], 'workspace_id': saved['workspace_id']})
                self.assertEqual(receipt['receipt']['receipt_id'], saved['receipt_id'])
                self.assertEqual(receipt['receipt']['current_state'], 'changed')
                await call(client, 'configure_assistant', {'request_id': 'rename-my-assistant', 'expected_version': 1,
                           'name': '周报助手', 'add_rule': {'text': '用简体中文', 'source_text': '以后用简体中文'}})
                return saved

        async def run():
            own = await setup(first_token, '先列需要拍板的事项')
            another = await setup(other_token, '先列下周风险')
            self.assertNotEqual(own['skill_id'], another['skill_id'])
            newer = catalog.model_copy(update={'version': 2, 'instructions': '仅用新版方法整理。'})
            self.assertEqual(import_catalog(self.repo, [newer])['added'], 1)
            for token, expected_rule, unauthorized in (
                (first_token, '先列需要拍板的事项', another), (other_token, '先列下周风险', own)
            ):
                async with Client(AuthenticatedTransport(self.settings.resource_url, token), cache=None) as client:
                    assistant = await call(client, 'get_assistant', {})
                    self.assertEqual(assistant['name'], '周报助手')
                    self.assertEqual(assistant['rules'], ['用简体中文'])
                    loaded = await call(client, 'get_skill', {'library': 'assistant', 'title': title})
                    self.assertEqual(loaded['skill']['public_version'], 1)
                    self.assertEqual(loaded['instructions'], catalog.instructions)
                    self.assertEqual(loaded['personal_rules'], [expected_rule])
                    self.assertIsNone(loaded['rule_sources'])
                    foreign = await client.call_tool('get_skill', {'skill_id': unauthorized['skill_id']})
                    self.assertEqual(foreign.structured_content['error']['code'], 'SKILL_NOT_FOUND')
                    denied = await client.call_tool('get_assistant', {'workspace_id': unauthorized['workspace_id']})
                    self.assertEqual(denied.structured_content['error']['code'], 'PERMISSION_DENIED')

            import_catalog(self.repo, [catalog.model_copy(update={'state': 'withdrawn'})])
            async with Client(AuthenticatedTransport(self.settings.resource_url, first_token), cache=None) as client:
                assistant = await call(client, 'get_assistant', {})
                self.assertFalse(assistant['skills'][0]['available'])
                withdrawn = await client.call_tool('get_skill', {'skill_id': own['skill_id']})
                self.assertEqual(withdrawn.structured_content['error']['code'], 'SKILL_UNAVAILABLE')
                await call(client, 'update_skill', {'request_id': 'switch-to-weekly-v2', 'expected_version': 2,
                           'skill_id': own['skill_id'], 'public_version': 2})
                loaded = await call(client, 'get_skill', {'skill_id': own['skill_id']})
                self.assertEqual(loaded['instructions'], newer.instructions)
                self.assertEqual(loaded['personal_rules'], ['先列需要拍板的事项'])
                evidence = await call(client, 'get_skill', {'skill_id': own['skill_id'], 'include_rule_sources': True})
                self.assertEqual(evidence['rule_sources'][0]['source_text'], '以后先列需要拍板的事项')
                stale = await client.call_tool('update_skill', {'request_id': 'stale-disable-skill', 'expected_version': 2,
                                                'skill_id': own['skill_id'], 'enabled': False})
                self.assertEqual(stale.structured_content['error']['code'], 'VERSION_CONFLICT')

        asyncio.run(run())
