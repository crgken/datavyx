import json
import unittest
from mcp_backend.source_projection import SourceViews


class CurrentBooleanEvidenceTests(unittest.TestCase):
    def fragments(self,text,value):
        views=SourceViews.__new__(SourceViews)
        views.sources={'s':{'message':text}}
        views.support={'f':[('s',{'quotes':[text]})]}
        return views.fragments({'id':'f','value_json':json.dumps({'type':'boolean','value':value,'unit':''})})

    def test_case_insensitive_literal_keeps_original_quote_and_offset(self):
        self.assertEqual(self.fragments('active=False.',False),
            [{'source_id':'s','start':7,'end':12,'quote':'False'}])

    def test_boolean_word_inside_another_word_is_not_fabricated_evidence(self):
        self.assertEqual(self.fragments('This statement is a falsehood.',False),[])
