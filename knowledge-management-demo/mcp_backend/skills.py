"""Catalog resolution and personal skills. Rules are returned as text, never run here."""
import json
from uuid import uuid4

from .domain import digest, encoded, key
from .errors import require
from .ingestion import request_key, skill_receipt_state
from .skill_discovery import LATEST, suggest


PUBLIC_VERSION = ('MATCH (s:KDSkillVersion {skill_id:$id}) '
                  'WHERE $version IS NULL OR s.version=$version '
                  'RETURN properties(s) AS row ORDER BY s.version DESC LIMIT 1')
PERSONAL_FIELDS = ('OPTIONAL MATCH (p:KDSkillVersion {skill_id:s.public_skill_id,version:s.public_version}) '
                   'RETURN properties(s) AS row, p.needs AS needs, p.outcome AS outcome, '
                   'p.reason AS reason, p.replacement AS replacement, '
                   'CASE WHEN s.public_skill_id IS NULL THEN true ELSE coalesce(p.state="published",false) '
                   'END AS base_available ')


def _public_summary(row):
    return {field: row.get(field) for field in ('skill_id', 'title', 'summary', 'category', 'version', 'needs', 'outcome')}


def _personal_summary(record):
    row = record['row']
    return {**_public_summary(row), 'library': 'personal', 'public_skill_id': row.get('public_skill_id'),
            'needs': record['needs'], 'outcome': record['outcome'], 'rule_count': len(json.loads(row['rules'])),
            'reason': record['reason'], 'replacement': record['replacement'],
            'public_version': row.get('public_version'), 'available': row['enabled'] and record['base_available']}


class Skills:
    def __init__(self, repository):
        self.repo = repository

    @staticmethod
    def _personal(tx, scope):
        row = tx.run('MATCH (w:KDWorkspace {id:$id,kind:"personal",owner_actor:$actor}) '
                     'RETURN w.id AS id', id=scope.workspace_id, actor=scope.actor).single()
        require(row, 'PERSONAL_WORKSPACE_REQUIRED', 'Use your own personal workspace for skills and assistants.', 403)

    @staticmethod
    def _assistant(tx, scope):
        row = tx.run('MATCH (a:KDSkillAssistant {id:$id,dataset:$d,actor:$actor}) RETURN properties(a) AS row',
                     id=scope.workspace_id, d=scope.dataset, actor=scope.actor).single()
        return row['row'] if row else {'id': scope.workspace_id, 'dataset': scope.dataset, 'actor': scope.actor,
                                      'name': 'My Assistant', 'version': 0, 'skill_ids': [], 'rules': '[]'}

    @staticmethod
    def _base(tx, skill_id, version=None, *, pinned=False):
        record = tx.run(PUBLIC_VERSION, id=skill_id, version=version).single()
        require(record, 'SKILL_UNAVAILABLE', 'This published skill version is unavailable.', 404)
        row = record['row']
        require(row['state'] == 'published' and (pinned or row.get('listed', True)),
                'SKILL_UNAVAILABLE', 'This version is unavailable.', 409,
                reason=row.get('reason'), replacement=row.get('replacement'))
        return row

    @staticmethod
    def _personal_records(tx, scope, ids):
        return list(tx.run('MATCH (s:KDPersonalSkill {dataset:$d,actor:$actor}) '
                           'WHERE s.skill_id IN $ids ' + PERSONAL_FIELDS,
                           d=scope.dataset, actor=scope.actor, ids=ids))

    def list_skills(self, scope, data):
        def read(tx, _revision):
            if data.recommend:
                self._personal(tx, scope)
                return suggest(tx, scope, data, self._assistant(tx, scope), self.repo.settings.guidance_enabled)
            filters = ('WHERE ($text IS NULL OR s.title_key CONTAINS $text OR s.summary_key CONTAINS $text) '
                       'AND ($category IS NULL OR s.category_key=$category) ')
            params = dict(text=key(data.text) if data.text else None,
                          category=key(data.category) if data.category else None,
                          offset=data.offset, limit=data.limit + 1)
            page = 'ORDER BY row.title_key,row.skill_id SKIP $offset LIMIT $limit'
            if data.library == 'public':
                query = (LATEST + 'AND ' + filters.removeprefix('WHERE ')
                         + 'RETURN properties(s) AS row ' + page)
                rows = [_public_summary(record['row']) for record in tx.run(query, **params)]
            else:
                self._personal(tx, scope)
                ids = self._assistant(tx, scope)['skill_ids'] if data.library == 'assistant' else None
                query = ('MATCH (s:KDPersonalSkill {dataset:$d,actor:$actor}) ' + filters
                         + 'AND ($ids IS NULL OR s.skill_id IN $ids) ' + PERSONAL_FIELDS + page)
                rows = [_personal_summary(record) for record in tx.run(
                    query, d=scope.dataset, actor=scope.actor, ids=ids, **params)]
            return {'workspace_id': scope.workspace_id, 'rows': rows[:data.limit],
                    'next_offset': data.offset + data.limit if len(rows) > data.limit else None}

        return self.repo.scoped(scope, read)

    def get_skill(self, scope, data):
        def read(tx, _revision):
            selector = ('($id IS NULL OR s.skill_id=$id) AND ($title IS NULL OR s.title_key=$title) ')
            params = dict(id=data.skill_id, title=key(data.title) if data.title else None)
            if data.library == 'public':
                query = (LATEST if data.version is None else
                         'MATCH (s:KDSkillVersion {state:"published",version:$version}) WHERE coalesce(s.listed,true) ')
                records = list(tx.run(query + 'AND ' + selector + 'RETURN properties(s) AS row LIMIT 2',
                                      version=data.version, **params))
                record = self._one(records)
                base = record['row']
                summary, rules = _public_summary(base), []
            else:
                self._personal(tx, scope)
                ids = self._assistant(tx, scope)['skill_ids'] if data.library == 'assistant' else None
                records = list(tx.run('MATCH (s:KDPersonalSkill {dataset:$d,actor:$actor}) WHERE ' + selector
                    + 'AND ($ids IS NULL OR s.skill_id IN $ids) ' + PERSONAL_FIELDS + 'ORDER BY row.skill_id LIMIT 2',
                    d=scope.dataset, actor=scope.actor, ids=ids, **params))
                record = self._one(records)
                row = record['row']
                summary, rules = _personal_summary(record), json.loads(row['rules'])
                require(summary['available'], 'SKILL_UNAVAILABLE', 'This personal skill or its pinned version is inactive.',
                        409, reason=summary['reason'], replacement=summary['replacement'])
                base = self._base(tx, row['public_skill_id'], row['public_version'], pinned=True) if row.get('public_skill_id') else row
            guide = json.loads(base.get('discovery_json', '{}'))
            trial_choices, after_trial = [], []
            if self.repo.settings.guidance_enabled:
                if guide.get('example_input'):
                    trial_choices = ['Use a sample', 'Use my own material']
                assistant = self._assistant(tx, scope) if data.library != 'public' else None
                if assistant is None:
                    after_trial = ['Save to my collection', 'Add to My Assistant']
                else:
                    in_assistant = row['skill_id'] in assistant['skill_ids']
                    summary['in_assistant'] = in_assistant
                    after_trial = ['Customize this format']
                    if not in_assistant:
                        after_trial.append('Add to My Assistant')
            return {'workspace_id': scope.workspace_id, 'skill': summary, 'instructions': base['instructions'],
                    'trial_choices': trial_choices, 'after_trial': after_trial,
                    'personal_rules': [rule['text'] for rule in rules],
                    'rule_sources': rules if data.include_rule_sources else None,
                    **{k: guide[k] for k in ('example_input','example_output','invitation','options','change_note') if k in guide},
                    **{field: base[field] for field in ('origin', 'license', 'attribution') if field in base}}

        return self.repo.scoped(scope, read)

    @staticmethod
    def _one(records):
        require(records, 'SKILL_NOT_FOUND', 'No skill matched in the selected library.', 404)
        require(len(records) == 1, 'CLARIFICATION_REQUIRED', 'Several skills matched. List candidates and ask which one to use.',
                409, clarification_required=True, questions=['Which skill in this library should I use?'])
        return records[0]

    def get_assistant(self, scope, data):
        def read(tx, _revision):
            self._personal(tx, scope)
            assistant = self._assistant(tx, scope)
            skills = {record['row']['skill_id']: _personal_summary(record)
                      for record in self._personal_records(tx, scope, assistant['skill_ids'])}
            rules = json.loads(assistant['rules'])
            return {'workspace_id': scope.workspace_id, 'name': assistant['name'], 'version': assistant['version'],
                    'skills': [dict(skills[skill_id], in_assistant=True) for skill_id in assistant['skill_ids'] if skill_id in skills],
                    'suggestions_enabled': assistant.get('suggestions_enabled', True),
                    'dismissed': assistant.get('dismissed', []),
                    'rules': [rule['text'] for rule in rules],
                    'rule_sources': rules if data.include_rule_sources else None}

        return self.repo.scoped(scope, read)

    def add_skill(self, scope, data):
        def change(tx):
            if data.add_to_assistant:
                self.repo.authorize(tx, scope, 'update')
            if data.public_skill_id:
                existing_id = digest([scope.dataset, scope.actor, data.public_skill_id])
                records = self._personal_records(tx, scope, [existing_id])
                if records:
                    row = records[0]['row']
                    require(_personal_summary(records[0])['available'], 'SKILL_UNAVAILABLE',
                            'Update or re-enable the existing personal skill first.', 409)
                    require(data.public_version in (None, row['public_version']), 'VERSION_CONFLICT',
                            'Update the existing personal skill to switch its public version.', 409)
                    created = False
                else:
                    base = self._base(tx, data.public_skill_id, data.public_version)
                    row = {'skill_id': existing_id, 'title': base['title'], 'summary': base['summary'],
                           'category': base['category'], 'public_skill_id': base['skill_id'],
                           'public_version': base['version']}
                    created = True
            else:
                row = {'skill_id': uuid4().hex, 'title': data.title, 'summary': data.summary,
                       'category': 'Custom', 'instructions': data.instructions}
                created = True
            if created:
                row.update(id=row['skill_id'], dataset=scope.dataset, actor=scope.actor,
                           version=1, enabled=True, rules='[]')
                self._search_keys(row)
                tx.run('CREATE (s:KDPersonalSkill) SET s=$row', row=row).consume()
            result = {'skill_id': row['skill_id'], 'skill_version': row['version']}
            changed = created
            if data.add_to_assistant:
                assistant = self._assistant(tx, scope)
                if row['skill_id'] not in assistant['skill_ids']:
                    require(len(assistant['skill_ids']) < 30, 'LIMIT_EXCEEDED', 'An assistant holds at most 30 skills.', 413)
                    assistant['skill_ids'] = [*assistant['skill_ids'], row['skill_id']]
                    self._save_assistant(tx, assistant)
                    changed = True
                result['assistant_version'] = assistant['version']
            return result, changed

        return self._write(scope, data, 'add_skill', 'record', change)

    def update_skill(self, scope, data):
        def change(tx):
            row = self._one(self._personal_records(tx, scope, [data.skill_id]))['row']
            require(row['version'] == data.expected_version, 'VERSION_CONFLICT', 'Reload this skill before editing.', 409)
            previous = dict(row)
            if data.public_version is not None:
                require(row.get('public_skill_id'), 'INVALID_ARGUMENT', 'This private skill has no public version.')
                base = self._base(tx, row['public_skill_id'], data.public_version)
                row.update(public_version=base['version'], title=base['title'], summary=base['summary'],
                           category=base['category'])
                self._search_keys(row)
            if data.instructions is not None:
                require(not row.get('public_skill_id'), 'INVALID_ARGUMENT', 'Add personal rules to customize public instructions.')
                row['instructions'] = data.instructions
            if data.reset_rules:
                row['rules'] = '[]'
            self._change_rules(row, data.add_rule, data.remove_rule)
            if data.enabled is not None:
                if data.enabled and row.get('public_skill_id'):
                    self._base(tx, row['public_skill_id'], row['public_version'], pinned=True)
                row['enabled'] = data.enabled
            if row != previous:
                row['version'] += 1
                tx.run('MATCH (s:KDPersonalSkill {id:$id,dataset:$d,actor:$actor}) SET s=$row',
                       id=row['id'], d=scope.dataset, actor=scope.actor, row=row).consume()
            return {'skill_id': row['skill_id'], 'skill_version': row['version']}, row != previous

        return self._write(scope, data, 'update_skill', 'update', change)

    def configure_assistant(self, scope, data):
        def change(tx):
            assistant = self._assistant(tx, scope)
            require(assistant['version'] == data.expected_version, 'VERSION_CONFLICT', 'Reload the assistant before editing.', 409)
            previous = dict(assistant)
            if data.skill_ids is not None:
                selected = self._personal_records(tx, scope, data.skill_ids)
                require(len(selected) == len(data.skill_ids), 'INVALID_REFERENCE',
                        'Select skills from your personal library.', 409)
                require(all(_personal_summary(item)['available'] or item['row']['skill_id'] in assistant['skill_ids']
                            for item in selected), 'SKILL_UNAVAILABLE', 'Select active personal skills.', 409)
                assistant['skill_ids'] = data.skill_ids
            if data.name is not None:
                assistant['name'] = data.name
            if data.suggestions_enabled is not None and data.suggestions_enabled != assistant.get('suggestions_enabled', True):
                assistant['suggestions_enabled'] = data.suggestions_enabled
            dismissed = set(assistant.get('dismissed', []))
            if data.dismiss and data.dismiss not in dismissed:
                self._base(tx, data.dismiss)
                require(len(dismissed) < 200, 'LIMIT_EXCEEDED', 'Up to 200 formats can be muted.', 413)
                assistant['dismissed'] = sorted(dismissed | {data.dismiss})
            if data.reconsider and data.reconsider in dismissed:
                assistant['dismissed'] = sorted(dismissed - {data.reconsider})
            self._change_rules(assistant, data.add_rule, data.remove_rule)
            if assistant != previous:
                self._save_assistant(tx, assistant)
            return {'assistant_version': assistant['version']}, assistant != previous

        return self._write(scope, data, 'configure_assistant', 'update', change)

    @staticmethod
    def _search_keys(row):
        for field in ('title', 'summary', 'category'):
            row[field + '_key'] = key(row[field])

    @staticmethod
    def _change_rules(row, add, remove):
        if add is None and remove is None:
            return
        rules = json.loads(row['rules'])
        if remove is not None:
            kept = [rule for rule in rules if rule['text'] != remove]
            require(len(kept) != len(rules), 'RULE_NOT_FOUND', 'Select an existing rule to remove.', 404)
            rules = kept
        if add is not None and not any(rule['text'] == add.text for rule in rules):
            require(len(rules) < 20, 'LIMIT_EXCEEDED', 'This configuration holds at most 20 rules.', 413)
            rules.append(add.model_dump())
        row['rules'] = encoded(rules)

    @staticmethod
    def _save_assistant(tx, row):
        row['version'] += 1
        tx.run('MERGE (a:KDSkillAssistant {id:$id,dataset:$d,actor:$actor}) SET a=$row',
               id=row['id'], d=row['dataset'], actor=row['actor'], row=row).consume()

    def _write(self, scope, data, operation, permission, change):
        receipt_id = request_key(scope, data.request_id)
        payload = data.model_dump(exclude={'workspace_id'})
        # Retries originating in V0.3 must retain the same request fingerprint.
        for field in ('suggestions_enabled', 'dismiss', 'reconsider'):
            if payload.get(field) is None:
                payload.pop(field, None)
        if not payload.get('reset_rules'):
            payload.pop('reset_rules', None)
        fingerprint = digest([operation, payload])

        def write(tx, revision):
            self._personal(tx, scope)
            previous = tx.run('MATCH (r:KDMCPRequest {dataset:$d,id:$id}) RETURN r.fingerprint AS hash,r.receipt AS receipt',
                              d=scope.dataset, id=receipt_id).single()
            if previous:
                require(previous['hash'] == fingerprint, 'IDEMPOTENCY_CONFLICT',
                        'This request ID was already used for a different body.', 409)
                receipt = json.loads(previous['receipt'])
                return {**receipt, 'idempotent': True, 'current_state': skill_receipt_state(tx, scope, receipt)}
            settings = self.repo.settings
            require(settings.mode == 'test' or settings.recording_enabled or scope.actor in settings.recording_actors,
                    'MAINTENANCE', 'Skill changes are temporarily disabled.', 503)
            details, changed = change(tx)
            receipt = {'operation': operation, 'status': 'applied' if changed else 'noop', 'request_id': data.request_id,
                       'receipt_id': receipt_id, 'workspace_id': scope.workspace_id, 'revision': revision + int(changed), **details}
            tx.run('CREATE (r:KDMCPRequest) SET r=$request WITH r MATCH (d:KDData {id:$d}) SET d.revision=$revision',
                   request={'id': receipt_id, 'dataset': scope.dataset, 'actor': scope.actor, 'client_id': scope.client_id,
                            'workspace_id': scope.workspace_id, 'request_id': data.request_id, 'fingerprint': fingerprint,
                            'receipt': encoded(receipt), 'event': operation}, d=scope.dataset, revision=receipt['revision']).consume()
            return receipt

        return self.repo.scoped(scope, write, permission=permission)
