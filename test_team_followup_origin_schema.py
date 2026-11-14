import unittest

from team_runtime.native_provider import result_schema, decode_result
from test_team_followups import delta


class OriginSchemaTests(unittest.TestCase):
    def test_new_concern_cannot_borrow_an_existing_unrelated_origin(self):
        units = [dict(ref='message:new', origin_ref='thread:new', source_at=20, text='A new packet')]
        candidates = [dict(source_key='thread:old#contract', origin_ref='thread:old', evidence_refs=[], revision=1)]
        schema = result_schema({'message:new'}, units, candidates)
        branches = schema['properties']['followups']['items']['anyOf']

        def allowed(update):
            return any(set(update) == set(branch['required']) and all(update[name] in prop['enum'] for name, prop in branch['properties'].items()
                           if 'enum' in prop) for branch in branches)

        invalid = delta(units[0], origin_ref='thread:old')
        self.assertFalse(allowed(invalid))
        with self.assertRaisesRegex(ValueError, 'origin is not evidenced'):
            decode_result(dict(summary='', findings=[], holes=[], followups=[invalid]), {'message:new'}, units, candidates)
        self.assertTrue(allowed(delta(units[0])))
        existing = delta(units[0])
        del existing['key']; del existing['origin_ref']
        existing['target_source_key'] = 'thread:old#contract'
        self.assertTrue(allowed(existing))
        result = decode_result(dict(summary='', findings=[], holes=[], followups=[existing]), {'message:new'}, units, candidates)
        self.assertEqual(result.followups[0]['key'], 'contract')
        self.assertEqual(result.followups[0]['origin_ref'], 'thread:old')

    def test_state_reference_must_match_origin_for_new_concerns(self):
        units = [dict(ref='message:'+x, origin_ref='thread:'+x) for x in ['a', 'b']]
        branches = result_schema(set(), units)['properties']['followups']['items']['anyOf']
        pairs = {(origin, state) for branch in branches
                 for origin in branch['properties']['origin_ref']['enum']
                 for state in branch['properties']['state_ref']['enum']}
        self.assertEqual(pairs, {('thread:a', 'message:a'), ('thread:b', 'message:b')})
