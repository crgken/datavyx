from copy import deepcopy
from dataclasses import replace
import json
import unittest
from mcp_backend.contracts import RecordInput, SourcesInput, FindInput, GetInput, QueryInput, ReceiptInput
from mcp_backend.mutation_contracts import UpdateInput,HistoryInput,SelectionMutation,RestoreInput
from mcp_backend.neo4j_repository import Repository
from mcp_backend.ingestion import Ingestion
from mcp_backend.mutations import Mutations
from mcp_backend.records import Records
from mcp_backend.query import Queries
from mcp_backend.permissions import PERMISSIONS
from mcp_backend.errors import KnowledgeError
from tests_mcp.support import test_settings,workspace,cleanup


# Synthetic public fixture. Real originals are only loaded from ignored local artifacts.
ORIGINAL='I bought a screen for $260 and a keyboard for $80 for my studio.'
CORRECTION='The screen was $240 and the keyboard was $70.'
AUTHORITY='Correct both prices. These are duplicate saves of the same purchase. Currency is US dollars.'


def span(text,quote):
    start=text.index(quote)
    return {'start':start,'end':start+len(quote),'quote':quote}


class SourceFieldTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo=Repository(test_settings());cls.repo.migrate()
        cls.store=Ingestion(cls.repo);cls.mutations=Mutations(cls.repo);cls.read=Records(cls.repo);cls.query=Queries(cls.repo)
    @classmethod
    def tearDownClass(cls):cls.repo.close()
    def setUp(self):
        self.scope=replace(workspace(self.repo),permissions=PERMISSIONS)
        self.original=ORIGINAL;self.correction=CORRECTION
        self.ids=[self.source('source-copy-'+str(i),self.original) for i in range(2)]
        self.correction_id=self.source('source-correction',self.correction,self.ids[0])
    def tearDown(self):cleanup(self.repo,self.scope)
    def source(self,key,text,external=''):
        receipt=self.store.record_information(self.scope,RecordInput(request_id=key,recording_mode='source_only',
            sources=[{'ref':'s','text':text,'external_ref':external}]))
        return receipt['source_ids']['s']
    def body(self,keyboard_only=False):
        fields=[]
        for name,old,new in [('screen','260','240'),('keyboard','80','70')]:
            field={'subject':span(self.original,name),'kind':'purchase_item','name':name,'predicate':'price',
                'evidence':span(self.original,f'{name} for ${old}'),'value_span':span(self.original,old),
                'baseline':{'type':'number','decimal':old,'unit':'USD',
                    'unit_quotes':[{'source_ref':'s','quote':'US dollars'}]}}
            if not keyboard_only or name=='keyboard':
                field['replacement']={'value':{'type':'number','decimal':new,'unit':'USD'},'inherit_unit':True,
                    'quotes':[{'source_ref':'c','quote':new}]}
            fields.append(field)
        return {'request_id':'source-fields-first','sources':[{'ref':'s','text':AUTHORITY}],
            'evidence_sources':[{'ref':'c','source_id':self.correction_id}],
            'instruction_quotes':[{'source_ref':'s','quote':AUTHORITY}],
            'changes':[{'action':'resolve_source_fields','source_ids':self.ids,'expected_revision':3,
                'fields':fields,'duplicate_quotes':[{'source_ref':'s','quote':AUTHORITY}],
                'quotes':[{'source_ref':'s','quote':AUTHORITY}]}]}
    def apply(self,body=None):return self.mutations.update_information(self.scope,UpdateInput.model_validate(body or self.body()))
    def current(self,sid=None):return self.read.get_sources(self.scope,SourcesInput(source_id=sid or self.ids[0]))['rows'][0]
    def state(self):return self.repo.transaction(lambda tx:[dict(r['n']) for r in tx.run(
        'MATCH (n {dataset:$d}) RETURN properties(n) AS n ORDER BY n.id',d=self.scope.dataset)])
    def keyboard(self):return next(f for f in self.current()['current_fields'] if f['name']=='keyboard')
    def correct_again(self):
        field=self.keyboard();text='Correct the keyboard price to 65.'
        body={'request_id':'source-fields-second','sources':[{'ref':'s','text':text}],
            'instruction_quotes':[{'source_ref':'s','quote':text}],
            'changes':[{'action':'replace_fact','entity_id':field['entity_id'],'expected_version':field['version'],
                'predicate':'price','fact_ids':[field['fact_id']],'quotes':[{'source_ref':'s','quote':text}],
                'replacements':[{'value':{'type':'number','decimal':'65','unit':''},'inherit_unit':True,
                    'quotes':[{'source_ref':'s','quote':text}]}]}]}
        return self.apply(body)
    def selection(self,entity):
        selector={'resource':'entity','ids':[entity]}
        found=self.read.find_records(self.scope,FindInput(selection=selector))
        return selector,found

    def test_duplicate_note_current_fields_and_history_chain(self):
        first=self.apply();self.assertEqual(first['revision'],4)
        self.assertEqual((first['matched_count'],first['applied_count']),(2,2))
        for sid in self.ids:
            result=self.current(sid);self.assertNotIn('text',result)
            self.assertNotIn('"80"',json.dumps(result));self.assertNotIn('"260"',json.dumps(result))
        self.assertEqual({f['name']:f['value']['value'] for f in self.current()['current_fields']},
            {'screen':'240','keyboard':'70'})
        self.assertEqual(self.query.query_records(self.scope,QueryInput(operation='COUNT',kind='purchase_item'))['count'],2)
        self.correct_again()
        self.assertEqual(self.keyboard()['value'],{'type':'number','value':'65','unit':'USD'})
        history=self.mutations.get_history(self.scope,HistoryInput(source_id=self.ids[1],predicate='price'))['rows']
        prices=[f['value_json'] for row in history for f in row['after'] if f['subject_id']==self.keyboard()['entity_id']]
        self.assertEqual([json.loads(v)['value'] for v in prices],['80','70','65'])
        original=self.read.get_sources(self.scope,SourcesInput(source_id=self.ids[0],view='original'))['rows'][0]
        self.assertEqual(original['text'],self.original)
        record=self.read.get_record(self.scope,GetInput(entity_id=self.keyboard()['entity_id'],include_history=True))
        self.assertEqual(record['facts']['total'],3)
        self.assertEqual(sum(bool(f['supersedes']) for f in record['facts']['rows']),2)

    def test_only_keyboard_correction_keeps_screen_current(self):
        self.apply(self.body(keyboard_only=True))
        self.assertEqual({f['name']:f['value']['value'] for f in self.current()['current_fields']},
            {'screen':'260','keyboard':'70'})
        self.assertEqual(self.query.query_records(self.scope,QueryInput(operation='SUM',kind='purchase_item',
            predicate='price',unit='USD'))['sum'],'330')

    def test_replay_and_rebinding_prevent_duplicate_objects(self):
        body=self.body();receipt=self.apply(body);before=self.state()
        self.assertTrue(self.apply(body)['idempotent']);self.assertEqual(before,self.state())
        body['request_id']='source-fields-another';body['changes'][0]['expected_revision']=4
        with self.assertRaises(KnowledgeError) as err:self.apply(body)
        self.assertEqual(err.exception.code,'ALREADY_STRUCTURED');self.assertEqual(before,self.state())

    def test_last_invalid_field_rolls_back_sources_objects_facts_and_revision(self):
        body=self.body();body['changes'][0]['fields'][-1]['baseline']['decimal']='81'
        before=self.state()
        with self.assertRaises(KnowledgeError):self.apply(body)
        self.assertEqual(before,self.state())
        self.assertFalse(self.store.get_receipt(self.scope,ReceiptInput(request_id=body['request_id']))['found'])

    def test_stale_revision_and_cross_workspace_source_are_rejected(self):
        for change in ('stale','foreign'):
            body=self.body()
            if change=='stale':body['changes'][0]['expected_revision']=2
            else:body['changes'][0]['source_ids'][0]='foreign-source'
            before=self.state()
            with self.assertRaises(KnowledgeError):self.apply(body)
            self.assertEqual(before,self.state())

    def test_bad_stored_quote_or_span_is_not_trusted(self):
        for change in ('quote','span'):
            body=self.body()
            if change=='quote':body['changes'][0]['fields'][0]['replacement']['quotes'][0]['quote']='241'
            else:body['changes'][0]['fields'][0]['value_span'].update(start=0,end=3)
            before=self.state()
            with self.assertRaises(KnowledgeError):self.apply(body)
            self.assertEqual(before,self.state())

    def test_same_text_is_not_automatically_merged(self):
        body=self.body();body['changes'][0]['source_ids']=[self.ids[0]]
        self.apply(body)
        self.assertEqual(self.current(self.ids[1])['text'],self.original)

    def test_external_ref_alone_does_not_apply_a_correction(self):
        self.assertEqual(self.current()['text'],self.original)
        self.assertEqual(self.current(self.correction_id)['text'],self.correction)

    def test_another_purchase_with_identical_words_has_separate_identity(self):
        self.apply()
        sid=self.source('source-another-purchase',self.original)
        body=self.body();body['request_id']='source-fields-other-purchase'
        body['changes'][0].update(source_ids=[sid],expected_revision=5)
        self.apply(body)
        self.assertEqual(self.query.query_records(self.scope,QueryInput(operation='COUNT',kind='purchase_item'))['count'],4)
        self.assertNotEqual(self.keyboard()['entity_id'],next(f['entity_id'] for f in self.current(sid)['current_fields'] if f['name']=='keyboard'))

    def test_unmapped_field_can_be_bound_later_without_rebinding_old_slot(self):
        body=self.body(keyboard_only=True);body['changes'][0]['fields']=body['changes'][0]['fields'][1:]
        self.apply(body)
        later=self.body(keyboard_only=True);later['request_id']='source-fields-bind-later'
        later['changes'][0].update(expected_revision=4,fields=later['changes'][0]['fields'][:1])
        self.apply(later)
        self.assertEqual({f['name']:f['value']['value'] for f in self.current()['current_fields']},
            {'screen':'260','keyboard':'70'})

    def test_currency_change_without_evidence_rolls_back_all_fields(self):
        body=self.body();body['changes'][0]['fields'][1]['replacement']['value']['unit']='CNY'
        before=self.state()
        with self.assertRaises(KnowledgeError) as err:self.apply(body)
        self.assertEqual(err.exception.code,'UNIT_INHERITANCE_MISMATCH');self.assertEqual(before,self.state())

    def test_binding_requires_record_permission_and_explicit_original_requires_history(self):
        before=self.state();old=self.scope
        self.scope=replace(old,permissions=frozenset({'read','update'}))
        with self.assertRaises(KnowledgeError) as err:self.apply()
        self.assertEqual(err.exception.code,'PERMISSION_DENIED')
        with self.assertRaises(KnowledgeError):self.read.get_sources(self.scope,SourcesInput(source_id=self.ids[0],view='original'))
        self.scope=old;self.assertEqual(before,self.state())

    def test_legacy_request_fingerprints_remain_compatible(self):
        from mcp_backend.domain import digest
        from mcp_backend.ingestion import request_key
        receipt=self.apply();field=self.keyboard()
        self.correct_again()
        stored=self.repo.transaction(lambda tx:dict(tx.run('MATCH (r:KDMCPRequest {dataset:$d,id:$id}) RETURN properties(r) AS r',
            d=self.scope.dataset,id=receipt['receipt_id']).single()['r']))
        # Default evidence_sources is intentionally excluded only when absent/empty.
        body=self.body();expected=UpdateInput.model_validate(body).model_dump(exclude={'workspace_id'})
        self.assertEqual(stored['fingerprint'],digest(['update',expected]))
        old_record=RecordInput(request_id='legacy-source-only',recording_mode='source_only',sources=[{'ref':'s','text':'Original text.'}])
        saved=self.store.record_information(self.scope,old_record)
        legacy=old_record.model_dump(exclude={'workspace_id','unresolved_correction'})
        stored=self.repo.transaction(lambda tx:dict(tx.run('MATCH (r:KDMCPRequest {dataset:$d,id:$id}) RETURN properties(r) AS r',
            d=self.scope.dataset,id=saved['receipt_id']).single()['r']))
        self.assertEqual(stored['fingerprint'],digest(legacy))

    def test_unresolved_text_is_saved_without_applying_or_exposing_as_current(self):
        body=RecordInput(request_id='source-unresolved',recording_mode='source_only',
            sources=[{'ref':'s','text':'Change its price to 70.'}],unresolved_correction=['Which purchase and field?'])
        receipt=self.store.record_information(self.scope,body)
        self.assertTrue(receipt['clarification_required']);self.assertEqual(receipt['objects_created'],0)
        self.assertTrue(self.store.record_information(self.scope,body)['idempotent'])
        sid=receipt['source_ids']['s']
        with self.assertRaises(KnowledgeError):self.current(sid)
        self.assertEqual(self.read.get_sources(self.scope,SourcesInput(source_id=sid,view='original'))['rows'][0]['text'],
            'Change its price to 70.')

    def test_current_fragments_are_exact_and_do_not_disclose_old_values(self):
        self.apply();self.correct_again()
        for sid in self.ids:
            view=self.current(sid)
            for field in view['current_fields']:
                for fragment in field['evidence']:
                    raw=self.read.get_sources(self.scope,SourcesInput(source_id=fragment['source_id'],view='original'))['rows'][0]['text']
                    self.assertEqual(raw[fragment['start']:fragment['end']],fragment['quote'])
            self.assertEqual(self.keyboard()['evidence'][0]['quote'],'65')

    def test_delete_restore_preserves_current_head(self):
        self.apply();self.correct_again();field=self.keyboard()
        selection,found=self.selection(field['entity_id']);text='Delete only this keyboard record.'
        body={'request_id':'source-fields-delete','sources':[{'ref':'s','text':text}],
            'instruction_quotes':[{'source_ref':'s','quote':text}], 'selection':selection,
            'expected_revision':found['selection_revision'],'expected_count':found['selection_count'],
            'selection_digest':found['selection_digest']}
        receipt=self.mutations.delete_information(self.scope,SelectionMutation.model_validate(body))
        self.assertFalse(any(f['name']=='keyboard' for f in self.current()['current_fields']))
        restored=self.mutations.restore_information(self.scope,RestoreInput(request_id='source-fields-restore',
            sources=[{'ref':'s','text':'Restore that deletion.'}],instruction_quotes=[{'source_ref':'s','quote':'Restore that deletion.'}],
            delete_receipt_id=receipt['receipt_id'],expected_revision=receipt['revision']))
        self.assertEqual(restored['status'],'applied');self.assertEqual(self.keyboard()['value']['value'],'65')
