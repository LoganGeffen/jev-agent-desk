import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from team_runtime.proactive import ProactiveStore, build_context, event_atoms, evaluate, timestamp

NOW = 1794157200


def atom(date=NOW):
    return {'ref': 'slack:exact', 'trigger_key': 'slack:C123:1', 'kind': 'slack_content_snapshot',
            'occurred_at': date, 'can_trigger': True, 'text': 'ML integration update'}


def context():
    return {'mandates': {'work': 2}, 'evidence': [atom()], 'working_memory': {}, 'user_direction': {}}


def candidate():
    return {'category': 'relevance', 'topic_key': 'ml-integration', 'text': 'This update may help the ML integration.',
            'reason': 'Specific overlap', 'trigger_ref': 'slack:exact', 'evidence_refs': ['slack:exact'], 'confidence': .95}


class ProactiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'ledger.db'
        self.store = ProactiveStore(self.path)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def claim(self, now=NOW, mandates=None):
        return self.store.claim(now, mandates=mandates or {'work': 2}, quiet_start=0, quiet_end=0)

    def test_origin_time_not_ingestion(self):
        row = {'scope': 'work', 'source_id': 'mail', 'event_id': '1', 'evidence_ref': 'mail:x',
               'payload': json.dumps({'kind': 'gmail_content_snapshot', 'messages': [{'id': 'x', 'email_ts': NOW - 86400}]})}
        self.assertEqual(event_atoms(row, NOW, 21600), [])
        self.assertIsNone(timestamp('2026-11-08T10:00:00'))

    def test_exact_citations_required(self):
        c = candidate(); c['evidence_refs'] = ['made-up']
        with self.assertRaises(ValueError):
            self.store.admit([c], context(), NOW)

    def test_restart_uncertainty_and_dedup(self):
        identifier = self.store.admit([candidate()], context(), NOW)[0]
        self.assertEqual(self.claim()['id'], identifier)
        self.store.close(); self.store = ProactiveStore(self.path)
        self.assertIsNone(self.claim(NOW + 4000))
        self.assertTrue(self.store.settle(identifier, 'uncertain', NOW + 4000))
        self.assertEqual(self.store.admit([candidate()], context(), NOW + 4001), [])

    def test_mandate_and_expiry(self):
        self.store.admit([candidate()], context(), NOW)
        self.assertIsNone(self.claim(mandates={'work': 3}))
        self.assertEqual(self.store.status()['counts'], {'stale': 1})
        self.store.admit([candidate()], context(), NOW + 1)
        self.assertIsNone(self.claim(NOW + 902))
        self.assertEqual(self.store.status()['counts'], {'expired': 1, 'stale': 1})

    def test_quiet_then_re_evaluation_after_expiry(self):
        self.store.admit([candidate()], context(), NOW)
        self.assertIsNone(self.store.claim(NOW, mandates={'work': 2}, quiet_start=0, quiet_end=24))
        self.assertIsNone(self.claim(NOW + 901))
        self.assertEqual(len(self.store.admit([candidate()], context(), NOW + 902)), 1)

    def test_cooldown(self):
        identifier = self.store.admit([candidate()], context(), NOW)[0]
        self.claim(); self.store.settle(identifier, 'delivered', NOW)
        c = candidate(); c['topic_key'] = 'other'; ctx = context(); ctx['evidence'][0]['trigger_key'] = 'other'
        self.store.admit([c], ctx, NOW + 1)
        self.assertIsNone(self.claim(NOW + 2))

    def test_calendar_latest_cancellation_suppresses_prior(self):
        db = Path(self.temp.name) / 'source.db'
        connection = sqlite3.connect(db)
        connection.executescript('''CREATE TABLE mandates(scope TEXT,revision INTEGER);
          CREATE TABLE user_intents(scope TEXT,text TEXT,source_ref TEXT,mandate_revision INTEGER,created_at REAL);
          CREATE TABLE source_monitor_status(scope TEXT,source_id TEXT,last_success_at REAL,last_error TEXT);
          CREATE TABLE source_events(event_id TEXT,scope TEXT,source_id TEXT,payload TEXT,evidence_ref TEXT,accepted_at REAL);''')
        connection.execute('INSERT INTO source_monitor_status VALUES (?,?,?,NULL)', ('work', 'calendar', NOW))
        for i, change in enumerate(['observed_or_updated', 'cancelled']):
            payload = {'kind': 'calendar_evidence', 'change': change, 'calendar_id': 'a', 'event_id': 'b',
                       'event': {'text': json.dumps({'start': {'dateTime': '2026-11-08T19:00:00Z'}})}}
            connection.execute('INSERT INTO source_events VALUES (?,?,?,?,?,?)', (str(i), 'work', 'calendar', json.dumps(payload), 'cal:a/b', NOW - 86400 + i))
        connection.commit(); connection.close()
        ctx = build_context({'databases': {'work': str(db)}, 'working_memory': self.temp.name}, NOW)
        self.assertEqual(ctx['evidence'], [])

    def test_source_change_invalidates_candidate(self):
        ctx = context(); ctx['sources'] = {'work:calendar': 'event-1'}
        self.store.admit([candidate()], ctx, NOW)
        self.assertIsNone(self.store.claim(NOW, mandates={'work': 2}, sources={'work:calendar': 'event-2'}, quiet_start=0, quiet_end=0))
        self.assertEqual(self.store.status()['counts'], {'stale': 1})

    def test_cross_scope_connection_preserves_both_citations(self):
        ctx = context()
        ctx['evidence'].append({'ref': 'working-brief:jev:fact:0', 'trigger_key': 'brief:jev:0',
            'kind': 'historical_synthesis', 'occurred_at': 0, 'can_trigger': False,
            'text': 'Current ML integration focus', 'underlying_refs': ['user:exact']})
        c = candidate(); c['evidence_refs'].append('working-brief:jev:fact:0')
        self.store.admit([c], ctx, NOW)
        result = self.claim()
        self.assertEqual(result['evidence_refs'], c['evidence_refs'])
        self.assertEqual(result['provenance'][1]['underlying_refs'], ['user:exact'])

    def test_unchanged_snapshot_skips_paid_call(self):
        class Provider:
            calls = 0
            def run(self, ctx):
                self.calls += 1
                return {'candidates': []}
        provider = Provider()
        config = {'db': str(self.path)}
        with patch('team_runtime.proactive.build_context', return_value=context()), patch('team_runtime.proactive.current_mandates', return_value={'work': 2}):
            self.assertEqual(evaluate(config, provider, NOW)['status'], 'evaluated')
            self.assertEqual(evaluate(config, provider, NOW + 1)['status'], 'unchanged')
        self.assertEqual(provider.calls, 1)


if __name__ == '__main__':
    unittest.main()
