import json
import unittest

from team_runtime.followup_classification import compact_schema, expand_compact


class CompactReviewTests(unittest.TestCase):
    def setUp(self):
        self.candidates=[{'record_id':52,'source_key':'mail:helene#packet','revision':4,'evidence_refs':['message:shared']},
                         {'record_id':930,'source_key':'mail:helene#other-key','revision':2,'evidence_refs':['message:shared']},
                         {'record_id':999,'source_key':'unrelated#request','revision':1,'evidence_refs':['not-supplied']}]
        self.units=[{'ref':'message:unrelated'},{'ref':'message:shared'}]
        self.review={'id':930,'label':'duplicate','duplicate_id':52,'evidence':[1],'reason':'Same request in the original message.'}

    def test_schema_uses_only_grounded_frozen_ids_and_zero_based_unit_indexes(self):
        result=compact_schema(self.candidates,self.units)
        properties=result['items']['properties']
        self.assertEqual(properties['id']['enum'],[52,930])
        self.assertEqual(properties['duplicate_id']['enum'],[None,52,930])
        self.assertEqual(properties['evidence']['items']['enum'],[0,1])
        self.assertEqual(properties['reason']['maxLength'],180)
        self.assertEqual(result['maxItems'],2)
        self.assertEqual(compact_schema(self.candidates,[])['maxItems'],0)

    def test_expansion_retains_model_decisions_and_exact_frozen_revision(self):
        expanded=expand_compact([self.review],self.candidates,self.units)
        self.assertEqual(expanded,[{'source_key':'mail:helene#other-key','revision':2,'classification':'duplicate',
            'duplicate_of':'mail:helene#packet','evidence_refs':['message:shared'],'reason':self.review['reason']}])
        self.assertLess(len(json.dumps([self.review])),len(json.dumps(expanded)))

    def test_invalid_indexes_ids_revision_injection_and_oversize_reason_rejected(self):
        changes=[{'id':True},{'id':123},{'duplicate_id':False},{'duplicate_id':123},
                 {'evidence':[-1]},{'evidence':[2]},{'evidence':[True]},{'evidence':[]},
                 {'revision':55},{'reason':'x'*181}]
        for change in changes:
            with self.subTest(change=change),self.assertRaises(ValueError):
                expand_compact([dict(self.review,**change)],self.candidates,self.units)

    def test_existing_original_evidence_and_duplicate_fences_still_apply(self):
        for review in [dict(self.review,evidence=[0]),dict(self.review,duplicate_id=930),
                       dict(self.review,label='context_only'),dict(self.review,id=999)]:
            with self.subTest(review=review),self.assertRaises(ValueError):
                expand_compact([review],self.candidates,self.units)
        with self.assertRaises(ValueError):
            expand_compact([self.review,dict(self.review,id=52,duplicate_id=930)],self.candidates,self.units)
        with self.assertRaises(ValueError):
            expand_compact([self.review,self.review],self.candidates,self.units)
