import importlib.util
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from team_runtime.brain import Brain, redact, session_digest
from team_runtime.compact_context import block
from team_runtime.loops import (active_rules, apply_deltas, compact_open, create_schema, feedback,
                                list_loops, record_notice_feedback)
from team_runtime.models import SourceEvent
from team_runtime.runtime import TeamRuntime
from team_runtime.sweep import SweepScheduler


def open_delta(ref='mail:1', title='Review Sam shipment'):
    return {'action': 'open', 'loop_id': None, 'expected_revision': None,
            'kind': 'owed_by_logan', 'title': title, 'counterpart': 'Sam', 'due_at': None,
            'status': 'open', 'priority': 'soon', 'evidence_refs': [ref], 'reason': 'explicit request'}


class LoopTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        create_schema(self.db)

    def tearDown(self):
        self.db.close()

    def test_open_ignores_a_suggested_slug_but_not_a_real_loop_id(self):
        suggested = open_delta() | {'loop_id': 'review-sam-shipment', 'expected_revision': 1}
        loop_id = apply_deltas(self.db, 'work', [suggested], {'mail:1'}, now=1)['applied'][0]
        self.assertNotEqual(loop_id, 'review-sam-shipment')
        clash = apply_deltas(self.db, 'work', [open_delta() | {'loop_id': loop_id}], {'mail:1'}, now=2)
        self.assertEqual(clash['applied'], [])
        self.assertEqual(len(list_loops(self.db, 'work')), 1)

    def test_strict_delta_validation_and_history(self):
        result = apply_deltas(self.db, 'work', [open_delta()], {'mail:1'}, now=1)
        loop_id = result['applied'][0]
        revision = list_loops(self.db, 'work')[0]['revision']
        bad = open_delta()
        bad.update(action='close', loop_id=loop_id, expected_revision=revision,
                   kind=None, title=None, counterpart=None, due_at=None, status='done', priority=None,
                   evidence_refs=[])
        unknown = dict(bad, loop_id='unknown_loop', evidence_refs=['mail:1'])
        result = apply_deltas(self.db, 'work', [bad, unknown], {'mail:1'}, now=2)
        self.assertEqual(len(result['rejected']), 2)
        outcomes = [row[0] for row in self.db.execute('SELECT outcome FROM loop_history ORDER BY history_id')]
        self.assertEqual(outcomes, ['applied', 'rejected', 'rejected'])
        close = dict(bad, evidence_refs=['mail:1'])
        self.assertEqual(apply_deltas(self.db, 'work', [close], {'mail:1'}, now=3)['applied'], [loop_id])
        self.assertEqual(list_loops(self.db, 'work', 'done')[0]['status'], 'done')

    def test_cap_summarization_and_rule_feedback(self):
        for index in range(63):
            apply_deltas(self.db, 'work', [open_delta(f'r:{index}', f'Loop {index}')], {f'r:{index}'}, now=index + 1)
        compact = compact_open(self.db, 'work')
        self.assertEqual(len(compact['loops']), 60)
        self.assertEqual(compact['omitted'], 3)
        row = compact['loops'][0]
        feedback(self.db, 'work', row['loop_id'], 'not_mine', 'Sam owns this', now=100)
        rules = active_rules(self.db, 'work')
        self.assertEqual(len(rules), 1)
        self.assertIn('Sam owns this', rules[0]['rule_text'])


class BrainTests(unittest.TestCase):
    def test_index_search_ranking_redaction_and_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            brain = Brain(root / 'brain.db', {'kevelin': ['kevlin']})
            brain.upsert(ref='old', scope='work', kind='memory', title='Kevelin invoice', body='old invoice', when=1)
            brain.upsert(ref='new', scope='work', kind='source_event', title='Kevlin invoice', body='new invoice ready', when=time.time())
            brain.upsert(ref='secret', scope='work', kind='memory', title='token', body='api_key=abcdefghijklmnop', when=time.time())
            brain.db.commit()
            self.assertEqual(brain.search('Kevelin invoice', 'work')[0]['ref'], 'new')
            self.assertNotIn('abcdefghijklmnop', brain.db.execute("SELECT body FROM brain_documents WHERE ref='secret'").fetchone()[0])
            session = root / 'session.jsonl'
            session.write_text('\n'.join(json.dumps(row) for row in (
                {'timestamp': '2026-11-24T10:00:00Z', 'cwd': '/tmp/project', 'message': {'role': 'user', 'content': 'Fix B-locus relaunch'}},
                {'timestamp': '2026-11-24T10:00:30Z', 'message': {'role': 'user', 'content': 'Keep the first ask intact'}},
                {'timestamp': '2026-11-24T10:01:00Z', 'message': {'role': 'assistant', 'content': 'Implemented the fix'}},
                {'timestamp': '2026-11-24T10:02:00Z', 'type': 'tool_result', 'content': 'SECRET TOOL OUTPUT'},
            )) + '\n')
            digest = session_digest(session)
            self.assertEqual(digest['last_ask'], 'Keep the first ask intact')
            self.assertIn('First ask: Fix B-locus relaunch', digest['body'])
            self.assertNotIn('SECRET TOOL OUTPUT', digest['body'])
            brain.index_sessions([root], active_within_days=10000)
            self.assertTrue(brain.search('B-locus relaunch', kinds=['session']))
            self.assertEqual(brain.index_sessions([root], active_within_days=10000), 0)
            brain.close()
        self.assertEqual(redact('password=hunter2secret'), '[REDACTED]')
        for secret in (
                'Authorization: Bearer abcdefghijklmnop',
                'AKIAABCDEFGHIJKLMNOP',
                'aws_secret_access_key=abcdefghijklmnop',
                'oauth_client_secret: abcdefghijklmnop',
                'stripe_api_key=abcdefghijklmnop'):
            self.assertNotIn('abcdefghijklmnop', redact(secret))

    def test_voice_calls_are_indexed_once_with_what_logan_said_and_what_was_done(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            record = sqlite3.connect(root / 'context.sqlite3')
            record.execute('CREATE TABLE events(id INTEGER PRIMARY KEY, at REAL, kind TEXT, session TEXT, text TEXT, detail TEXT)')
            record.executemany('INSERT INTO events(at,kind,session,text,detail) VALUES (?,?,?,?,?)', [
                (100.0, 'voice', 'talk1', 'Send the hotel address to the trip session', json.dumps(
                    {'tool': 'send', 'args': {'session': 'trip', 'message': 'Hotel Julamis, Calle 53', 'logan_said': 'x'},
                     'result': 'Sent to trip. RESULT TEXT'})),
                (101.0, 'voice', 'talk1', '', json.dumps({'tool': 'timeline', 'args': {}, 'result': 'Open sessions'})),
                (102.0, 'prompt', 'other', 'Julamis in a session prompt', None),
                (103.0, 'voice', 'talk1', '', json.dumps({'tool': 'open', 'args': {'pointer': 'elsewhere'}})),
                (104.0, 'voice', 'talk1', 'Open the nowhere thing', json.dumps({'tool': 'open', 'args': {'pointer': 'nowhere'}, 'error': 'No such pointer'})),
            ])
            record.commit()
            brain = Brain(root / 'brain.db')
            self.assertEqual(brain.index_voice(root / 'context.sqlite3'), 2)
            hit = brain.search('hotel address Julamis', 'work')[0]
            self.assertEqual((hit['ref'], hit['kind'], hit['when']), ('voice:1', 'voice', 100.0))
            body = brain.db.execute("SELECT body FROM brain_documents WHERE ref='voice:1'").fetchone()[0]
            self.assertIn('Logan said to the voice agent: Send the hotel address to the trip session', body)
            self.assertIn('called send with session: trip; message: Hotel Julamis, Calle 53.', body)
            self.assertNotIn('RESULT TEXT', body)
            self.assertIn('It failed: No such pointer', brain.db.execute("SELECT body FROM brain_documents WHERE ref='voice:5'").fetchone()[0])
            self.assertEqual(brain.db.execute("SELECT count(*) FROM brain_documents WHERE ref IN ('voice:2','voice:4')").fetchone()[0], 0)
            self.assertEqual(brain.index_voice(root / 'context.sqlite3'), 0)
            record.execute("INSERT INTO events(at,kind,session,text,detail) VALUES (105.0,'voice','talk2','What is the lineage run doing',?)",
                           (json.dumps({'tool': 'open', 'args': {'pointer': 'lineage'}}),))
            record.commit(); record.close()
            self.assertEqual(brain.index_voice(root / 'context.sqlite3'), 1)
            self.assertEqual(brain.index_voice(root / 'missing.sqlite3'), 0)
            brain.close()

    def test_session_digest_ignores_injected_turns_and_uses_ai_title(self):
        with tempfile.TemporaryDirectory() as folder:
            session = Path(folder) / 'session.jsonl'
            session.write_text('\n'.join(json.dumps(row) for row in (
                {'type': 'user', 'message': {'role': 'user', 'content': '# AGENTS.md instructions for /home/x'}},
                {'type': 'user', 'message': {'role': 'user', 'content': 'Pack for Mexico <system-reminder>noise</system-reminder>'}},
                {'type': 'user', 'isMeta': True, 'message': {'role': 'user', 'content': 'Caveat: local command'}},
                {'type': 'ai-title', 'aiTitle': 'Mexico packing'},
                {'type': 'assistant', 'message': {'role': 'assistant', 'content': 'List ready'}},
                {'type': 'user', 'isCompactSummary': True, 'message': {'role': 'user', 'content': 'This session is being continued'}},
            )) + '\n')
            digest = session_digest(session)
            self.assertEqual(digest['title'], 'Mexico packing')
            self.assertEqual(digest['last_ask'], 'Pack for Mexico')
            self.assertNotIn('AGENTS', digest['body'])
            self.assertNotIn('noise', digest['body'])

    def test_compact_context_cap(self):
        loops = [dict(open_delta(str(i), 'x' * 240), loop_id=str(i), priority='now') for i in range(30)]
        sessions = [{'name': 's' * 100, 'cwd': '/tmp/' + 'x' * 100, 'last_ask': 'a' * 300,
                     'last_result': 'r' * 300, 'state': 'idle'} for _ in range(30)]
        text = block({'work': loops}, sessions, limit=2000)
        self.assertLessEqual(len(text.encode()), 2000)
        self.assertLessEqual(sum(line.startswith('- [') for line in text.splitlines()), 15)
        self.assertIn('brain_search', text)


class LedgerSweepTests(unittest.TestCase):
    def test_opt_in_sweep_updates_ledger_and_legacy_commits(self):
        class Provider:
            last_run_metadata = {'started_at': 1, 'completed_at': 2, 'prompt_bytes': 100,
                                 'output_bytes': 20, 'input_tokens': 25, 'output_tokens': 5,
                                 'resolved_model': 'gpt-5.6-sol', 'status': 'complete'}
            def run_ledger_sweep(self, payload):
                self.last_run_metadata = {'started_at': 1, 'completed_at': 2, 'prompt_bytes': 100,
                    'output_bytes': 20, 'input_tokens': 25, 'output_tokens': 5,
                    'resolved_model': 'gpt-5.6-sol', 'status': 'complete'}
                ref = payload['new_items'][0]['evidence_ref']
                return {'deltas': [open_delta(ref)], 'notify': [], 'brief': None}
            def publish(self, task, result, outcome):
                pass
        with tempfile.TemporaryDirectory() as folder:
            runtime = TeamRuntime(Path(folder) / 'team.db', pull_forward=False)
            runtime.accept_batch('work', 'mail', None, '1',
                [SourceEvent('e1', 'i1', 1, {'text': 'Please review the Sam shipment'}, 'mail:1')])
            scheduler = SweepScheduler(runtime, Provider(), scope='work', interval_seconds=1800,
                max_events=64, max_bytes=100000, ledger=True)
            outcomes = scheduler.run_due(time.time() + 1801)
            self.assertEqual(len(outcomes), 2)
            self.assertEqual(list_loops(runtime.connection, 'work')[0]['title'], 'Review Sam shipment')
            self.assertEqual(runtime.connection.execute('SELECT input_tokens FROM sweep_usage').fetchone()[0], 25)
            scheduler.close(); runtime.close()

    def test_ledger_selection_fits_token_budget_and_overflows_the_rest(self):
        seen = {}
        class Provider:
            last_run_metadata = {'status': 'complete'}
            def run_ledger_sweep(self, payload):
                seen['payload'] = payload
                return {'deltas': [], 'notify': [], 'brief': None}
            def publish(self, *args):
                pass
        class Brain:
            def search(self, query, scope, limit=3):
                return [{'kind': 'session', 'ref': 'session:x', 'title': 't', 'when': 1, 'snippet': 'y' * 900}] * limit
        with tempfile.TemporaryDirectory() as folder:
            runtime = TeamRuntime(Path(folder) / 'team.db', pull_forward=False)
            runtime.accept_batch('work', 'mail', None, '1', [
                SourceEvent(f'big-{index}', f'i{index}', 1, {'text': f'Request {index} ' + 'x' * 6000}, f'mail:{index}')
                for index in range(30)])
            scheduler = SweepScheduler(runtime, Provider(), scope='work', interval_seconds=1800,
                                       max_events=64, max_bytes=196608, ledger=True, brain=Brain())
            outcomes = scheduler.run_due(time.time() + 1801)
            self.assertNotIn('failed', [item['status'] for item in outcomes])
            payload = seen['payload']
            self.assertLessEqual((len(json.dumps(payload, ensure_ascii=False).encode()) + 3) // 4, 25000 - 500)
            self.assertLess(len(payload['new_items']), 30)
            pending = runtime.connection.execute(
                "SELECT count(*) FROM source_events WHERE disposition='pending'").fetchone()[0]
            self.assertEqual(pending, 0)
            scheduler.close(); runtime.close()

    def test_no_event_sweep_creates_durable_due_notice(self):
        class Provider:
            last_run_metadata = {}
            def run_ledger_sweep(self, payload):
                self.last_run_metadata = {'started_at': 1, 'completed_at': 2, 'prompt_bytes': 10,
                    'resolved_model': 'gpt-5.6-sol', 'status': 'complete'}
                return {'deltas': [], 'notify': [], 'brief': None}
            def publish(self, *args):
                pass
        with tempfile.TemporaryDirectory() as folder:
            runtime = TeamRuntime(Path(folder) / 'team.db', pull_forward=False)
            now = time.time()
            delta = open_delta('calendar:1', 'Call Patrick') | {
                'kind': 'dated_obligation', 'counterpart': 'Patrick', 'due_at': now + 3600,
                'priority': 'now'}
            apply_deltas(runtime.connection, 'work', [delta], {'calendar:1'}, now=now)
            runtime.connection.commit()
            scheduler = SweepScheduler(runtime, Provider(), scope='work', interval_seconds=1800,
                                       max_events=64, max_bytes=100000, ledger=True)
            outcomes = scheduler.run_due(now + 1801)
            self.assertEqual(len(outcomes), 2)
            notice = runtime.connection.execute('SELECT * FROM sweep_notices').fetchone()
            self.assertIsNotNone(notice)
            record_notice_feedback(runtime.connection, notice['notice_id'], 'keep', now=now + 1802)
            runtime.connection.commit()
            self.assertEqual(runtime.connection.execute('SELECT verdict FROM notice_feedback').fetchone()[0], 'keep')
            scheduler.close(); runtime.close()

    def test_failed_ledger_provider_records_usage(self):
        class Provider:
            last_run_metadata = {}
            def run_ledger_sweep(self, payload):
                self.last_run_metadata = {'started_at': 1, 'completed_at': 2, 'prompt_bytes': 10,
                                          'resolved_model': 'gpt-5.6-sol', 'status': 'failed:RuntimeError'}
                raise RuntimeError('synthetic failure')
        with tempfile.TemporaryDirectory() as folder:
            runtime = TeamRuntime(Path(folder) / 'team.db', pull_forward=False)
            runtime.accept_batch('work', 'mail', None, '1',
                [SourceEvent('failure-event', 'i1', 1, {'text': 'Review failure path'}, 'mail:failure')])
            scheduler = SweepScheduler(runtime, Provider(), scope='work', interval_seconds=1800,
                                       max_events=64, max_bytes=100000, ledger=True)
            outcomes = scheduler.run_due(time.time() + 1801)
            self.assertEqual(len(outcomes), 2)
            self.assertEqual(runtime.connection.execute('SELECT status FROM sweep_usage').fetchone()[0],
                             'failed:RuntimeError')
            scheduler.close(); runtime.close()

    def test_ledger_finalization_failure_rolls_back_and_fails_running_tasks(self):
        class Provider:
            last_run_metadata = {'status': 'complete'}
            def run_ledger_sweep(self, payload):
                return {'deltas': [open_delta(payload['new_items'][0]['evidence_ref'])],
                        'notify': [], 'brief': None}
            def publish(self, *args):
                pass
        with tempfile.TemporaryDirectory() as folder:
            runtime = TeamRuntime(Path(folder) / 'team.db', pull_forward=False)
            runtime.accept_batch('work', 'mail', None, '1',
                [SourceEvent('finalization-event', 'i1', 1, {'text': 'Review'}, 'mail:finalization')])
            runtime.connection.execute('''INSERT INTO sweep_usage(
                scope,started_at,completed_at,prompt_bytes,model,status) VALUES (?,?,?,?,?,?)''',
                ('work', 1, 2, 10, 'gpt-5.6-sol', 'complete'))
            runtime.connection.commit()
            original = runtime.commit_role_result
            calls = {'count': 0}
            def fail_second(*args, **kwargs):
                calls['count'] += 1
                if calls['count'] == 2:
                    raise RuntimeError('synthetic finalization failure')
                return original(*args, **kwargs)
            runtime.commit_role_result = fail_second
            scheduler = SweepScheduler(runtime, Provider(), scope='work', interval_seconds=1800,
                                       max_events=64, max_bytes=100000, ledger=True)
            outcomes = scheduler.run_due(time.time() + 1801)
            self.assertEqual(len(outcomes), 2)
            self.assertEqual(runtime.connection.execute('SELECT count(*) FROM loops').fetchone()[0], 0)
            self.assertTrue(all(runtime.task(item['task_id'])['status'] != 'running' for item in outcomes))
            statuses = [row[0] for row in runtime.connection.execute(
                'SELECT status FROM sweep_usage ORDER BY usage_id')]
            self.assertEqual(statuses, ['complete', 'failed:finalization:RuntimeError'])
            scheduler.close(); runtime.close()


class MigrationTests(unittest.TestCase):
    def test_fixture_dry_run_filters_merges_and_batches(self):
        spec = importlib.util.spec_from_file_location('loop_migration', Path(__file__).parent / 'scripts' / 'build_loops_from_followups.py')
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'fixture.db'
            db = sqlite3.connect(path)
            db.execute('''CREATE TABLE followups(source_key TEXT,scope TEXT,origin_ref TEXT,title TEXT,owner TEXT,
                owner_confidence TEXT,status TEXT,next_check TEXT,evidence_refs TEXT,closure_evidence TEXT,
                source_record_refs TEXT,source_at REAL,first_source_at REAL,superseded_by TEXT,revision INTEGER,
                authority TEXT,created_at REAL,updated_at REAL)''')
            now = time.time()
            rows = [
                ('a', 'work', 'o', 'Review Sam shipment', None, 'unknown', 'unknown', None, '["r1"]', '[]', '[]', now, now, None, 1, 'x', now, now),
                ('b', 'work', 'o', 'Review Sam shipment!', None, 'unknown', 'open', None, '["r2"]', '[]', '[]', now, now, None, 1, 'x', now, now),
                ('c', 'work', 'o', 'Empty', None, 'unknown', 'unknown', None, '[]', '[]', '[]', now, now, None, 1, 'x', now, now),
                ('d', 'work', 'o', 'Ancient', None, 'unknown', 'unknown', None, '["r4"]', '[]', '[]', now-40*86400, now-40*86400, None, 1, 'x', now, now),
            ]
            db.executemany('INSERT INTO followups VALUES (' + ','.join('?' for _ in rows[0]) + ')', rows); db.commit(); db.close()
            candidates, dropped = module.load_candidates(path, 'work', now=now)
            class Classifier:
                def classify(self, batch):
                    self.sizes = getattr(self, 'sizes', []) + [len(batch)]
                    return [{'record_id': item['record_id'], 'verdict': 'keep', 'kind': 'owed_by_logan',
                             'priority': 'soon', 'counterpart': 'Sam', 'reason': 'keep'} for item in batch]
            classifier = Classifier(); result = module.build_review(candidates, dropped, classifier)
            self.assertEqual(len(result['kept']), 1)
            self.assertEqual(len(result['merges']), 1)
            self.assertEqual(len(result['deterministic_drops']), 2)
            output = Path(folder) / 'review.md'
            module.write_review(output, path, 'work', result)
            self.assertTrue(output.exists())
            self.assertEqual(sqlite3.connect(path).execute('SELECT count(*) FROM followups').fetchone()[0], 4)
            review = output.with_suffix('.json')
            changed = sqlite3.connect(path)
            changed.execute("UPDATE followups SET revision=revision+1 WHERE source_key='a'")
            changed.commit(); changed.close()
            with self.assertRaisesRegex(ValueError, 'source changed'):
                module.apply_review(path, review)
            self.assertEqual(sqlite3.connect(path).execute('SELECT count(*) FROM loops').fetchone()[0], 0)
            backup = next(Path(folder).glob('fixture.db.before-loops-*.bak'))
            self.assertEqual(sqlite3.connect(backup).execute(
                "SELECT revision FROM followups WHERE source_key='a'").fetchone()[0], 2)


if __name__ == '__main__':
    unittest.main()
