import unittest
from team_runtime.followups import evidence_units


class SlackProvenanceTests(unittest.TestCase):
    def test_later_search_header_does_not_date_earlier_neighbor(self):
        text = ('Channel: DM (ID: D123)\nMessage_ts: 1794493111.605079\n'
                'Text: I like these flyers\nContext before: \n'
                '- From: Other Message_ts: 1794435898.606289 job completed\n\n---\n\n'
                'Channel: Group DM (ID: C456)\nMessage_ts: 1794435898.606289\n'
                'Text: job completed; tomorrow I will check results\n')
        units = {u['ref']: u for u in evidence_units([{'payload': {'messages': {'text': text}}}])}
        later = units['slack:D123:1794493111.605079']
        earlier = units['slack:C456:1794435898.606289']
        self.assertNotIn('job completed', later['text'])
        self.assertEqual(earlier['source_at'], 1794435898.606289)
        self.assertIn('tomorrow', earlier['text'])
        context = next(u for key, u in units.items() if key.startswith('slack-context:'))
        self.assertIsNone(context['source_at'])
        self.assertFalse(context['closure_eligible'])

    def test_thread_parent_and_reply_have_distinct_original_timestamps(self):
        text = ('=== THREAD PARENT MESSAGE ===\nMessage TS: 1700000000.000001\nCan I run it?\n'
                '=== THREAD REPLIES (1 total) ===\n--- Reply 1 of 1 ---\n'
                'Message TS: 1700000300.000001\nDo not run it yet\n')
        units = evidence_units([{'payload': {'threads': [{'channel_id': 'C123',
            'thread_ts': '1700000000.000001', 'text': text}]}}])
        self.assertEqual(len(units), 2)
        self.assertNotIn('Do not run', units[0]['text'])
        self.assertEqual(units[1]['source_at'], 1700000300.000001)
        self.assertEqual(units[0]['origin_ref'], units[1]['origin_ref'])

    def test_unrecognized_composite_never_borrows_first_timestamp(self):
        text = ('Channel: DM (ID: D123)\nMessage TS: 1700000000.000001\nfirst\n'
                'Message TS: 1700000300.000001\nsecond completed\n')
        units = evidence_units([{'payload': {'messages': text}}])
        self.assertEqual(len(units), 1)
        self.assertIsNone(units[0]['source_at'])
        self.assertFalse(units[0]['closure_eligible'])
