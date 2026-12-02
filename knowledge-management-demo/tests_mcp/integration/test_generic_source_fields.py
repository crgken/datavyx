"""Business-neutral field correction acceptance; all data is synthetic."""
from dataclasses import replace
import json
import unittest
from mcp_backend.contracts import RecordInput,SourcesInput,QueryInput
from mcp_backend.mutation_contracts import UpdateInput,HistoryInput
from mcp_backend.neo4j_repository import Repository
from mcp_backend.ingestion import Ingestion
from mcp_backend.mutations import Mutations
from mcp_backend.records import Records
from mcp_backend.query import Queries
from mcp_backend.permissions import PERMISSIONS
from mcp_backend.errors import KnowledgeError
from tests_mcp.support import test_settings,workspace,cleanup


def span(text,quote):
    start=text.index(quote)
    return {'start':start,'end':start+len(quote),'quote':quote}


class GenericSourceFieldTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo=Repository(test_settings());cls.repo.migrate()
        cls.store=Ingestion(cls.repo);cls.mutations=Mutations(cls.repo);cls.read=Records(cls.repo)
    @classmethod
    def tearDownClass(cls):cls.repo.close()
    def setUp(self):self.scope=replace(workspace(self.repo),permissions=PERMISSIONS)
    def tearDown(self):cleanup(self.repo,self.scope)
    def source(self,text):
        saved=self.store.record_information(self.scope,RecordInput(request_id='generic-original-source',
            recording_mode='source_only',sources=[{'ref':'s','text':text}]))
        return saved['source_ids']['s']
    def apply(self,body):return self.mutations.update_information(self.scope,UpdateInput.model_validate(body))
    def current(self,sid):return self.read.get_sources(self.scope,SourcesInput(source_id=sid))['rows'][0]
    def body(self,sid,fields,text='Apply the explicitly named field corrections.'):
        return {'request_id':'generic-resolve-fields','sources':[{'ref':'s','text':text}],
            'instruction_quotes':[{'source_ref':'s','quote':text}],
            'changes':[{'action':'resolve_source_fields','source_ids':[sid],'expected_revision':1,
                'fields':fields,'quotes':[{'source_ref':'s','quote':text}]}]}
    def fields(self):
        original='😀 Project Maple owner=Alice; active=True; capacity=12. Project Oak owner=Dana.'
        fields=[]
        for predicate,token,baseline,new in [
            ('owner','Alice',{'type':'text','text':'Alice'},{'type':'text','text':'Bob'}),
            ('active','True',{'type':'boolean','boolean':True},{'type':'boolean','boolean':False}),
            ('capacity','12',{'type':'number','decimal':'12','unit':''},{'type':'number','decimal':'18','unit':''})]:
            replacement_token={'owner':'Bob','active':'False','capacity':'18'}[predicate]
            fields.append({'subject':span(original,'Project Maple'),'kind':'team_project','name':'Project Maple',
                'predicate':predicate,'evidence':span(original,'Project Maple owner=Alice; active=True; capacity=12.'),
                'value_span':span(original,token),'baseline':baseline,
                'replacement':{'value':new,'quotes':[{'source_ref':'s','quote':replacement_token}]}})
        fields.append({'subject':span(original,'Project Oak'),'kind':'team_project','name':'Project Oak',
            'predicate':'owner','evidence':span(original,'Project Oak owner=Dana.'),'value_span':span(original,'Dana'),
            'baseline':{'type':'text','text':'Dana'}})
        return original,fields
    def setup_mixed(self):
        original,fields=self.fields();sid=self.source(original)
        body=self.body(sid,fields,'Project Maple owner=Bob; active=False; capacity=18. Correct these three fields only.')
        return original,sid,body
    def state(self):return self.repo.transaction(lambda tx:[dict(r['n']) for r in tx.run(
        'MATCH (n {dataset:$d}) RETURN properties(n) AS n ORDER BY n.id',d=self.scope.dataset)])

    def test_text_boolean_number_and_unaffected_object_are_current(self):
        original,sid,body=self.setup_mixed();self.apply(body)
        fields={(f['name'],f['predicate']):f for f in self.current(sid)['current_fields']}
        self.assertEqual(len({f['entity_id'] for f in fields.values()}),2)
        self.assertEqual(fields[('Project Maple','owner')]['value']['value'],'Bob')
        self.assertIs(fields[('Project Maple','active')]['value']['value'],False)
        self.assertEqual(fields[('Project Maple','capacity')]['value']['value'],'18')
        self.assertEqual(fields[('Project Oak','owner')]['value']['value'],'Dana')
        self.assertEqual(fields[('Project Maple','active')]['evidence'][0]['quote'],'False')
        self.assertEqual(fields[('Project Maple','owner')]['version'],2)
        self.assertEqual(self.read.get_sources(self.scope,SourcesInput(source_id=sid,view='original'))['rows'][0]['text'],original)

    def test_sequential_multi_field_corrections_have_separate_chains(self):
        _,sid,body=self.setup_mixed();self.apply(body)
        fields={f['predicate']:f for f in self.current(sid)['current_fields'] if f['name']=='Project Maple'}
        text='Project Maple owner=Carla; active=True; capacity=24.'
        values={'owner':{'type':'text','text':'Carla'},'active':{'type':'boolean','boolean':True},
            'capacity':{'type':'number','decimal':'24','unit':''}}
        tokens={'owner':'Carla','active':'True','capacity':'24'}
        changes=[{'action':'replace_fact','entity_id':f['entity_id'],'expected_version':f['version'],
            'predicate':p,'fact_ids':[f['fact_id']],'quotes':[{'source_ref':'s','quote':text}],
            'replacements':[{'value':values[p],'quotes':[{'source_ref':'s','quote':tokens[p]}]}]} for p,f in fields.items()]
        self.apply({'request_id':'generic-second-correction','sources':[{'ref':'s','text':text}],
            'instruction_quotes':[{'source_ref':'s','quote':text}],'changes':changes})
        current={f['predicate']:f for f in self.current(sid)['current_fields'] if f['name']=='Project Maple'}
        self.assertEqual({p:f['value']['value'] for p,f in current.items()},{'owner':'Carla','active':True,'capacity':'24'})
        self.assertEqual(current['owner']['version'],3)
        for predicate,expected in [('owner',['Alice','Bob','Carla']),('active',[True,False,True]),('capacity',['12','18','24'])]:
            history=self.mutations.get_history(self.scope,HistoryInput(entity_id=current[predicate]['entity_id'],predicate=predicate))['rows']
            self.assertEqual([json.loads(f['value_json'])['value'] for e in history for f in e['after']],expected)

    def test_one_object_only_one_changed_field_retains_other_fields(self):
        _,sid,body=self.setup_mixed()
        for field in body['changes'][0]['fields']:
            if field['predicate']!='owner':field.pop('replacement',None)
        self.apply(body)
        fields={f['predicate']:f['value']['value'] for f in self.current(sid)['current_fields'] if f['name']=='Project Maple'}
        self.assertEqual(fields,{'owner':'Bob','active':True,'capacity':'12'})

    def test_last_type_error_rolls_back_every_field(self):
        _,_,body=self.setup_mixed()
        body['changes'][0]['fields'][2]['replacement']['value']={'type':'text','text':'18'}
        before=self.state()
        with self.assertRaises(KnowledgeError) as error:self.apply(body)
        self.assertEqual(error.exception.code,'SCHEMA_CONFLICT');self.assertEqual(self.state(),before)

    def test_same_display_name_in_one_note_does_not_merge_objects(self):
        original='Sensor A sample=10. Sensor B sample=20.';sid=self.source(original);fields=[]
        for subject,old,new in [('Sensor A','10','12'),('Sensor B','20',None)]:
            field={'subject':span(original,subject),'kind':'instrument','name':'Sensor','predicate':'sample',
                'evidence':span(original,f'{subject} sample={old}.'),'value_span':span(original,old),
                'baseline':{'type':'number','decimal':old,'unit':''}}
            if new:field['replacement']={'value':{'type':'number','decimal':new,'unit':''},'quotes':[{'source_ref':'s','quote':new}]}
            fields.append(field)
        self.apply(self.body(sid,fields,'Correct Sensor A sample to 12 only.'))
        rows=self.current(sid)['current_fields']
        self.assertEqual({f['name'] for f in rows},{'Sensor'})
        self.assertEqual(len({f['entity_id'] for f in rows}),2)
        self.assertEqual({f['value']['value'] for f in rows},{'12','20'})

    def test_decimal_and_literal_unit_label_without_currency_inference(self):
        original='Device voltage=3.30 V.';sid=self.source(original)
        field={'subject':span(original,'Device'),'kind':'lab_device','name':'Device','predicate':'voltage',
            'evidence':span(original,original),'value_span':span(original,'3.30'),
            'baseline':{'type':'number','decimal':'3.3','unit':'V','unit_quotes':[{'source_ref':'s','quote':'V'}]},
            'replacement':{'value':{'type':'number','decimal':'5.00','unit':''},'inherit_unit':True,
                'quotes':[{'source_ref':'s','quote':'5.00'}]}}
        self.apply(self.body(sid,[field],'Correct Device voltage to 5.00 V.'))
        row=self.current(sid)['current_fields'][0]
        self.assertEqual(row['value'],{'type':'number','value':'5','unit':'V'})
        self.assertEqual(row['evidence'][0]['quote'],'5.00')

    def test_chinese_text_and_non_bmp_offsets(self):
        original='😀设备甲的位置是上海。';sid=self.source(original)
        field={'subject':span(original,'设备甲'),'kind':'设备','name':'设备甲','predicate':'位置',
            'evidence':span(original,original),'value_span':span(original,'上海'),
            'baseline':{'type':'text','text':'上海'},'replacement':{'value':{'type':'text','text':'杭州'},
                'quotes':[{'source_ref':'s','quote':'杭州'}]}}
        self.apply(self.body(sid,[field],'设备甲的位置更正为杭州。'))
        row=self.current(sid)['current_fields'][0]
        self.assertEqual(row['value']['value'],'杭州')
        self.assertEqual(row['evidence'][0]['quote'],'杭州')
