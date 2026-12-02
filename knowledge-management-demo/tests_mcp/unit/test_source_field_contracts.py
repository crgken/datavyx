import unittest
from types import SimpleNamespace
from pydantic import ValidationError
from mcp_backend.contracts import RecordInput
from mcp_backend.mutation_contracts import UpdateInput,TextSpan
from tests_mcp.integration import test_source_fields as fixture


class SourceFieldContractTests(unittest.TestCase):
    def body(self):
        return fixture.SourceFieldTests.body(SimpleNamespace(original=fixture.ORIGINAL,
            ids=['first-source','duplicate-source'],correction_id='correction-source'))

    def test_duplicate_sources_require_explicit_user_evidence(self):
        body=self.body();body['changes'][0]['duplicate_quotes']=[]
        with self.assertRaises(ValidationError):UpdateInput.model_validate(body)

    def test_duplicate_or_overlapping_source_refs_are_rejected(self):
        for ref in ('s','c'):
            body=self.body();body['evidence_sources'].append({'ref':ref,'source_id':'other-source'})
            with self.assertRaises(ValidationError):UpdateInput.model_validate(body)

    def test_stored_instructions_cannot_authorize_new_mutation(self):
        body=self.body();body['instruction_quotes']=[{'source_ref':'c','quote':'70'}]
        with self.assertRaises(ValidationError):UpdateInput.model_validate(body)

    def test_quotes_cannot_reference_an_undeclared_source(self):
        body=self.body();body['changes'][0]['fields'][0]['replacement']['quotes'][0]['source_ref']='unknown'
        with self.assertRaises(ValidationError):UpdateInput.model_validate(body)

    def test_unicode_spans_use_code_points_not_utf16_units(self):
        TextSpan(start=0,end=2,quote='😀键')
        with self.assertRaises(ValidationError):TextSpan(start=0,end=3,quote='😀键')

    def test_invalid_span_boundaries_fail_before_database_write(self):
        for start,end in ((-1,1),(2,1),(0,17000)):
            with self.assertRaises(ValidationError):TextSpan(start=start,end=end,quote='x')

    def test_unresolved_correction_cannot_contain_canonical_facts(self):
        body={'request_id':'unit-unresolved','sources':[{'ref':'s','text':'Change that price.'}],
            'unresolved_correction':['Which record?'],
            'entities':[{'ref':'e','action':'create','kind':'item','name':'inferred',
                'quotes':[{'source_ref':'s','quote':'price'}]}]}
        with self.assertRaises(ValidationError):RecordInput.model_validate(body)

    def test_inherited_unit_cannot_smuggle_new_denomination_quotes(self):
        body=self.body()
        body['changes'][0]['fields'][0]['replacement']['value']['unit_quotes']=[{'source_ref':'s','quote':'US dollars'}]
        with self.assertRaises(ValidationError):UpdateInput.model_validate(body)
