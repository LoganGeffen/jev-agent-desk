import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from team_runtime.connected_sources import ConnectedSource
from team_runtime.models import SourceEvent
from team_runtime.native_provider import result_schema
from team_runtime.runtime import TeamRuntime
from team_runtime.session_sources import LocalSessionSource
from team_runtime.sources import SourceCoverageError


class Client:
    def __init__(self, handler): self.handler = handler
    def read(self, tool, args, **identity): return self.handler(tool, args)


class PollingRepairTests(unittest.TestCase):
    def test_fixed_windows_do_not_replay_history_after_fingerprint_eviction(self):
        rows = list(range(1001, 1601))
        def handler(tool, args):
            if tool == 'gmail.search_emails':
                lower = int(re.search(r'after:(\d+)', args['query'])[1])
                upper = int(re.search(r'before:(\d+)', args['query'])[1])
                matches = [n for n in reversed(rows) if lower < n < upper]
                start = int(args.get('next_page_token', 0)); end = start + args['max_results']
                return {'emails': [{'id': str(n), 'thread_id': str(n)} for n in matches[start:end]],
                        'next_page_token': str(end) if end < len(matches) else None}
            return {'responses': [{'id': n, 'messages': [{'id': n, 'payload': {'mime_type': 'text/plain', 'body': {'content': 'message ' + n}}}]} for n in args['thread_ids']]}
        source = ConnectedSource('mail', 'work', {'kind': 'gmail', 'link_id': 'test', 'account_email': 'test@example.test',
            'include_content': True, 'continuous_since': 1000, 'pages_per_poll': 4, 'content_limit': 20}, Client(handler))
        cursor = None; observed = []; evicted = 0
        with patch('team_runtime.connected_content.time.time', return_value=2000):
            for _ in range(60):
                batch = source.poll(cursor); cursor = batch.cursor
                for e in batch.events:
                    observed += [m['id'] for t in e.payload['threads'] for m in t['messages']]
                    evicted += e.payload['fingerprints_evicted']
                if json.loads(cursor).get('covered_until') == 2000: break
        self.assertGreater(evicted, 0)
        self.assertEqual(len(observed), 600); self.assertEqual(len(set(observed)), 600)
        with patch('team_runtime.connected_content.time.time', return_value=2100):
            batch = source.poll(cursor)
        self.assertFalse(batch.events)
        self.assertEqual(json.loads(batch.cursor)['covered_until'], 2100)

    def test_page_limit_keeps_fresh_head_and_retries_smaller_window(self):
        def handler(tool, args):
            if args.get('cursor') == 'exhausted': raise SourceCoverageError('connected source page_limit_exceeded')
            return {'results': 'Message TS: 2080.000001\nNew current message', 'pagination_info': 'End of results'}
        source = ConnectedSource('dm', 'work', {'kind': 'slack_dms', 'link_id': 'test', 'include_content': True,
            'continuous_since': 1000}, Client(handler))
        cursor = json.dumps({'sequence': 1, 'digest': None, 'scan': {'start': 1000, 'end': 2000, 'cursor': 'exhausted'}})
        with patch('team_runtime.connected_content.time.time', return_value=2100): batch = source.poll(cursor)
        state = json.loads(batch.cursor)
        self.assertEqual(state['scan'], {'start': 1000, 'end': 1500, 'cursor': None})
        self.assertNotIn('covered_until', state)
        self.assertIn('New current message', repr(batch.events))
        self.assertIn('coverage_gap', batch.events[0].payload)

    def test_fresh_sources_and_oldest_backlog_both_reach_frozen_batch(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = TeamRuntime(Path(folder) / 'db'); self.addCleanup(runtime.close)
            runtime.ensure_responsibility('aware', 'work', 'awareness', 300, 0)
            history = tuple(SourceEvent(f'old{i:04}', f'old{i:04}', 1,
                {'kind': 'session_evidence', 'timestamp': '2026-10-01T00:00:00Z', 'text': 'history'}, 'session:' + str(i)) for i in range(500))
            runtime.accept_batch('work', 'history', None, 'one', history)
            runtime.accept_batch('work', 'mail', None, 'one', (SourceEvent('fresh', 'fresh', 1, {'text': 'new'}, 'mail:new'),))
            task = runtime.schedule_due(require_events=True, event_limit=8)[0]
            context = runtime.role_context(task['task_id']); ids = {e['event_id'] for e in context.pending_events}
            self.assertIn('fresh', ids); self.assertIn('old0000', ids)
            self.assertEqual(len(ids), 8); self.assertEqual(len(runtime.pending_events('work')), 501)

    def test_current_session_tail_does_not_wait_for_old_log(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); path = root / 'session.jsonl'; sid = '00000000-0000-4000-8000-000000000001'
            def message(identifier, text): return {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'id': identifier, 'content': [{'type': 'output_text', 'text': text}]}}
            rows = [{'type': 'session_meta', 'payload': {'id': sid, 'cwd': '/project'}}, message('old', 'old')]
            rows += [{'type': 'ignored', 'padding': 'x' * 30000} for _ in range(100)]
            rows += [message('new', 'current answer')]
            path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
            source = LocalSessionSource('sessions', 'work', {'codex_sessions': folder, 'claude_projects': str(root / 'absent'), 'current_tail': True})
            with patch('team_runtime.session_sources.codex_threads', return_value=[{'id': sid, 'rollout_path': str(path), 'cwd': '/project'}]):
                first = source.poll(None); second = source.poll(first.cursor)
            self.assertIn('current answer', repr(first.events))
            state = json.loads(first.cursor)
            self.assertGreater(state['files'][str(path)]['pending_bytes'], 0)
            self.assertEqual(state['live_files'][str(path)]['pending_bytes'], 0)
            runtime = TeamRuntime(root / 'db'); self.addCleanup(runtime.close)
            runtime.accept_batch('work', 'sessions', None, first.cursor, first.events)
            self.assertEqual(runtime.accept_batch('work', 'sessions', first.cursor, second.cursor, second.events), 0)

    def test_provider_schema_constrains_references_without_relaxing_validation(self):
        schema = result_schema({'source:real'})
        for name in ('findings', 'holes'):
            self.assertEqual(schema['properties'][name]['items']['properties']['evidence_refs']['items']['enum'], ['source:real'])
            self.assertEqual(schema['properties'][name]['maxItems'], 16)
        self.assertEqual(result_schema(set())['properties']['findings']['items']['properties']['evidence_refs']['maxItems'], 0)

    def test_event_larger_than_batch_budget_still_progresses_with_partial_coverage(self):
        from team_runtime.models import RoleResult
        from team_runtime.scheduler import TeamScheduler
        with tempfile.TemporaryDirectory() as folder:
            runtime = TeamRuntime(Path(folder) / 'db'); self.addCleanup(runtime.close)
            runtime.accept_batch('work', 'large', None, 'one', (
                SourceEvent('large', 'large', 1, {'text': 'x' * 200000}, 'source:large'),))
            runtime.ensure_responsibility('aware', 'work', 'awareness', 300, 0)
            class Provider:
                def run(self, role, context):
                    assert context.pending_events[0]['content_omitted']
                    return RoleResult('Partial observation', followup_reviewed_refs=[unit['ref'] for unit in context.followup_evidence])
            scheduler = TeamScheduler(runtime, Provider()); self.addCleanup(scheduler.close)
            result = scheduler.run_due(1)[0]
            self.assertEqual(result['status'], 'partial')
            self.assertEqual(result['consumed_events'], 1)
            self.assertIn('full review remains outstanding', runtime.holes('work')[0]['description'])

    def test_large_fresh_and_old_events_share_budget_without_starvation(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = TeamRuntime(Path(folder) / 'db'); self.addCleanup(runtime.close)
            runtime.ensure_responsibility('aware', 'work', 'awareness', 300, 0)
            runtime.accept_batch('work', 'history', None, 'one', (
                SourceEvent('old', 'old', 1, {'text': 'x' * 60000, 'timestamp': '2026-10-01T00:00:00Z'}, 'source:old'),))
            runtime.accept_batch('work', 'fresh', None, 'one', (
                SourceEvent('new', 'new', 1, {'text': 'x' * 60000}, 'source:new'),))
            task = runtime.schedule_due(require_events=True)[0]
            context = runtime.role_context(task['task_id'])
            self.assertEqual({e['event_id'] for e in context.pending_events}, {'old', 'new'})
            self.assertLess(sum(len(json.dumps(e, ensure_ascii=False).encode()) for e in context.pending_events), 48 * 1024)

    def test_initial_current_tail_keeps_latest_messages_in_short_log(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); path = root / 'session.jsonl'; sid = '00000000-0000-4000-8000-000000000001'
            rows = [{'type': 'session_meta', 'payload': {'id': sid, 'cwd': '/project'}}]
            rows += [{'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                'id': str(i), 'content': [{'type': 'output_text', 'text': 'turn ' + str(i)}]}} for i in range(500)]
            path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
            source = LocalSessionSource('sessions', 'work', {'codex_sessions': folder, 'claude_projects': str(root / 'absent'), 'current_tail': True})
            with patch('team_runtime.session_sources.codex_threads', return_value=[{'id': sid, 'rollout_path': str(path), 'cwd': '/project'}]):
                batch = source.poll(None)
            self.assertIn('turn 499', {e.payload['text'] for e in batch.events})
            state = json.loads(batch.cursor)
            self.assertEqual(state['live_files'][str(path)]['pending_bytes'], 0)
            self.assertGreater(state['files'][str(path)]['pending_bytes'], 0)
