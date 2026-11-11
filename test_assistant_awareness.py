from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from team_runtime.assistant_awareness import (
    AwarenessService, ReadOnlyLedger, ResultConflict, WorkerResult, operational_inventory,
)
from team_runtime.models import SourceEvent, UserPrincipal
from team_runtime.monitor import TeamMonitor
from team_runtime.runtime import TeamRuntime
from team_runtime.sources import SourceBatch, SourceCoverageError

NOW = 1794400000.0
SCOPE = 'project'


class FlakySource:
    """Succeeds on the first poll, then fails with a coverage error."""

    source_id = 'flaky'
    scope = SCOPE

    def __init__(self):
        self.calls = 0

    def poll(self, cursor):
        self.calls += 1
        if cursor is None:
            event = SourceEvent('flaky-1', 'item', 1, {'kind': 'snapshot', 'text': 'first'}, 'flaky:1')
            return SourceBatch('cursor-1', (event,))
        raise SourceCoverageError('upstream read failed')


class EmptyProvider:
    def run(self, role, context):
        raise AssertionError('no role analysis is expected in these tests')


class AwarenessCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = self.root / 'team.sqlite3'
        self.runtime = TeamRuntime(self.db)
        self.addCleanup(self.runtime.close)
        self.principal = UserPrincipal('logan', True, frozenset({SCOPE}))
        self.service = self.make_service()

    def make_service(self, **overrides):
        options = dict(scope=SCOPE, clock=lambda: NOW, freshness_seconds=600, notice_ttl_seconds=3600)
        options.update(overrides)
        return AwarenessService(self.runtime, **options)

    def coverage_for(self, source_id, now=NOW):
        return next(item for item in self.service.source_coverage(now) if item['source_id'] == source_id)

    def test_failed_source_retains_cursor_and_is_unavailable(self):
        source = FlakySource()
        monitor = TeamMonitor(self.runtime, (source,), EmptyProvider(), scope=SCOPE,
                              socket_path=self.root / 'state' / 'monitor.sock', poll_seconds=1, role_seconds=60)
        self.addCleanup(monitor.scheduler.close)
        monitor._poll_sources()
        self.assertEqual(self.runtime.current_cursor(SCOPE, 'flaky'), 'cursor-1')
        monitor._poll_sources()
        self.assertEqual(source.calls, 2)
        self.assertEqual(self.runtime.current_cursor(SCOPE, 'flaky'), 'cursor-1')
        item = self.coverage_for('flaky')
        self.assertEqual(item['data_state'], 'unavailable')
        self.assertEqual(item['last_error'], 'upstream read failed')
        self.assertTrue(item['cursor_retained'])
        self.assertIsNotNone(item['last_success_at'])
        self.assertEqual(item['pending_events'], 1)
        gap = next(gap for gap in self.service.gaps() if gap['source_id'] == 'flaky')
        self.assertEqual(gap['kind'], 'unavailable')
        self.assertTrue(gap['cursor_retained'])

    def test_stale_source_visible_once_per_outage_across_restart(self):
        self.runtime.record_source_poll(SCOPE, 'calendar', accepted_events=1, observed_at=NOW - 7200)
        self.runtime.record_source_poll(SCOPE, 'git', accepted_events=1, observed_at=NOW - 30)
        states = {item['source_id']: item['data_state'] for item in self.service.source_coverage()}
        self.assertEqual(states, {'calendar': 'stale', 'git': 'fresh'})
        self.assertEqual([gap['source_id'] for gap in self.service.gaps()], ['calendar'])
        created = self.service.refresh_coverage_notices()
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]['level'], 'context')
        self.assertEqual(self.service.refresh_coverage_notices(), [])
        restarted = self.make_service()
        self.assertEqual(restarted.refresh_coverage_notices(), [])
        view = restarted.attention_view()
        self.assertEqual(view['nudges'], [])
        self.assertEqual([n['topic_key'] for n in view['context_updates']], ['coverage:calendar'])
        self.assertEqual(view['coverage']['states']['stale'], 1)
        self.runtime.record_source_poll(SCOPE, 'calendar', accepted_events=1, observed_at=NOW - 5)
        restarted.refresh_coverage_notices()
        self.assertEqual(restarted.attention_view()['context_updates'], [])
        self.assertEqual(restarted.notice(created[0]['notice_id'])['status'], 'superseded')

    def test_expected_source_never_polled_is_unobserved(self):
        service = self.make_service(expected_sources=('slack',))
        self.assertEqual(service.source_coverage()[0]['data_state'], 'unobserved')
        self.assertEqual(service.gaps()[0]['kind'], 'unobserved')

    def test_irrelevant_result_is_quiet_context(self):
        outcome = self.service.observe_worker_result(WorkerResult(
            'r-1', 'worker-a', 'result', 'Finished an unrelated benchmark.', evidence_refs=['worker-a:log#1']))
        self.assertEqual(outcome['classification'], 'context')
        view = self.service.attention_view()
        self.assertEqual(view['nudges'], [])
        self.assertEqual([n['result_id'] for n in view['context_updates']], ['r-1'])

    def test_important_result_visible_acknowledged_once_and_not_repeated_after_restart(self):
        commitment = self.runtime.add_commitment(self.principal, SCOPE, 'Review the chart.', 'user:1')
        result = WorkerResult('r-2', 'ml-worker', 'result', 'Rerun dropped the score by three points.',
                              evidence_refs=['ml-worker:receipt#rerun'], related_refs=[commitment['commitment_id']])
        outcome = self.service.observe_worker_result(result)
        self.assertEqual(outcome['classification'], 'nudge')
        self.assertEqual(outcome['links'][0]['type'], 'commitment')
        self.assertTrue(outcome['links'][0]['current'])
        notice = outcome['notice']
        view = self.service.attention_view()
        self.assertEqual([n['notice_id'] for n in view['nudges']], [notice['notice_id']])
        delivery = self.service.record_delivery(notice['notice_id'], 'voice', 'spoken')
        self.assertFalse(delivery['acknowledged'])
        self.assertEqual(len(self.service.attention_view()['nudges']), 1)
        acknowledged = self.service.acknowledge(notice['notice_id'], 'logan', 'user:2')
        self.assertEqual(acknowledged['status'], 'acknowledged')
        self.assertEqual(self.service.attention_view()['nudges'], [])
        restarted = self.make_service()
        replay = restarted.observe_worker_result(result)
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['notice']['status'], 'acknowledged')
        self.assertEqual(restarted.attention_view()['nudges'], [])
        self.assertEqual(restarted.worker_results()[0]['result_id'], 'r-2')
        with self.assertRaises(ResultConflict):
            restarted.observe_worker_result(WorkerResult('r-2', 'ml-worker', 'result', 'Different text.',
                                                         evidence_refs=['ml-worker:receipt#rerun']))

    def test_high_importance_result_without_links_is_visible(self):
        outcome = self.service.observe_worker_result(WorkerResult(
            'r-3', 'worker-b', 'blocked', 'Credentials expired; cannot continue.',
            evidence_refs=['worker-b:log#9'], importance='high'))
        self.assertEqual(outcome['classification'], 'nudge')
        self.assertEqual(outcome['notice']['kind'], 'worker_blocked')

    def test_expired_notice_is_quiet(self):
        self.runtime.add_commitment(self.principal, SCOPE, 'Ship the report.', 'user:1')
        task = self.runtime.create_task(SCOPE, 'coordinator', 'Build the report')
        task = self.runtime.claim_task(task['task_id'], 'worker-c')
        outcome = self.service.observe_worker_result(WorkerResult(
            'r-4', 'worker-c', 'result', 'Report built.', evidence_refs=['worker-c:artifact']))
        self.assertEqual(outcome['classification'], 'nudge')
        self.assertEqual(outcome['links'][0]['id'], task['task_id'])
        self.assertEqual(len(self.service.attention_view(NOW + 10)['nudges']), 1)
        later = self.service.attention_view(NOW + 3601)
        self.assertEqual(later['nudges'], [])
        self.assertEqual(self.service.notice(outcome['notice']['notice_id'])['status'], 'expired')

    def test_process_exit_never_becomes_ready_result(self):
        self.runtime.add_commitment(self.principal, SCOPE, 'Wait for the rerun.', 'user:1')
        task = self.runtime.create_task(SCOPE, 'coordinator', 'Rerun')
        self.runtime.claim_task(task['task_id'], 'ml-worker')
        outcome = self.service.observe_worker_result(WorkerResult(
            'r-5', 'ml-worker', 'exit', 'Process exited with code 0.', evidence_refs=['tmux:pane-exit']))
        self.assertEqual(outcome['classification'], 'context')
        self.assertIn('process exit is not a result', outcome['reason'])
        self.assertTrue(any(link['current'] for link in outcome['links']))
        view = self.service.attention_view()
        self.assertEqual(view['nudges'], [])
        self.assertEqual(view['context_updates'][0]['kind'], 'worker_exit')
        unverified = self.service.observe_worker_result(WorkerResult('r-6', 'ml-worker', 'result', 'Done, trust me.'))
        self.assertEqual(unverified['classification'], 'context')

    def test_correction_after_nudge_flags_stale_basis_and_new_result_supersedes(self):
        commitment = self.runtime.add_commitment(self.principal, SCOPE, 'Review the chart.', 'user:1')
        first = self.service.observe_worker_result(WorkerResult(
            'r-7', 'ml-worker', 'result', 'Score dropped two points.', evidence_refs=['ml:1'],
            related_refs=[commitment['commitment_id']], topic_key='ml-rerun'))
        self.runtime.admit_correction(self.principal, SCOPE, 'threshold', 'three points', 'user:2')
        view = self.service.attention_view()
        self.assertEqual(view['nudges'], [])
        self.assertEqual([n['notice_id'] for n in view['stale_basis']], [first['notice']['notice_id']])
        second = self.service.observe_worker_result(WorkerResult(
            'r-8', 'ml-worker', 'result', 'Score dropped three points.', evidence_refs=['ml:2'],
            related_refs=[commitment['commitment_id']], topic_key='ml-rerun'))
        self.assertEqual(self.service.notice(first['notice']['notice_id'])['status'], 'superseded')
        view = self.service.attention_view()
        self.assertEqual([n['notice_id'] for n in view['nudges']], [second['notice']['notice_id']])
        self.assertTrue(view['nudges'][0]['basis_current'])

    def test_synthesis_input_is_bounded_and_explicit(self):
        self.runtime.record_source_poll(SCOPE, 'calendar', error='native API request failed', observed_at=NOW - 60)
        events = tuple(SourceEvent(f'e-{index}', f'item-{index}', 1, {'kind': 'snapshot', 'text': 'x' * 2000},
                                   f'bulk:{index}') for index in range(40))
        self.runtime.accept_batch(SCOPE, 'bulk', None, 'c1', events)
        self.runtime.record_source_poll(SCOPE, 'bulk', accepted_events=40, observed_at=NOW - 10)
        self.service.observe_worker_result(WorkerResult('r-9', 'w', 'progress', 'Halfway.'))
        payload = self.service.synthesis_input(max_bytes=16 * 1024)
        encoded = json.dumps(payload, ensure_ascii=False).encode()
        self.assertLessEqual(len(encoded), 16 * 1024)
        self.assertEqual({gap['kind'] for gap in payload['gaps']}, {'unavailable'})
        self.assertEqual(payload['context_window']['pending_events']['total_matching'], 40)
        self.assertIn('limitations', payload)
        self.assertIn('authority', payload)
        self.assertEqual(payload['pending_notices'][0]['level'], 'context')
        full = self.service.synthesis_input(max_bytes=512 * 1024)
        self.assertEqual(full['omitted'], {})
        self.assertTrue(full['pending_events'])

    def test_read_only_attachment_and_operational_inventory(self):
        self.runtime.record_source_poll(SCOPE, 'git', accepted_events=1, observed_at=NOW - 20)
        self.runtime.record_source_poll(SCOPE, 'calendar', error='native API request failed', observed_at=NOW - 20)
        reader = AwarenessService(scope=SCOPE, path=self.db, read_only=True, clock=lambda: NOW)
        self.addCleanup(reader.close)
        self.assertEqual({i['source_id']: i['data_state'] for i in reader.source_coverage()},
                         {'calendar': 'unavailable', 'git': 'fresh'})
        with self.assertRaises(ReadOnlyLedger):
            reader.observe_worker_result(WorkerResult('r-10', 'w', 'result', 'x', evidence_refs=['e']))
        config = self.root / 'monitor.json'
        config.write_text(json.dumps({'scope': SCOPE, 'db': str(self.db), 'sources': [
            {'id': 'git', 'kind': 'git'}, {'id': 'calendar', 'kind': 'calendar'}, {'id': 'slack', 'kind': 'slack'}]}))
        report = operational_inventory([config], NOW, processes={str(config.resolve()): [4242]})
        service = report['services'][0]
        self.assertEqual(service['process'], {'alive': True, 'pids': [4242],
                                              'meaning': 'a live process does not prove fresh data; see data_freshness'})
        freshness = service['data_freshness']
        self.assertEqual(freshness['states'], {'fresh': 1, 'partial': 0, 'stale': 0, 'unavailable': 1, 'unobserved': 1})
        self.assertEqual({gap['source_id'] for gap in freshness['gaps']}, {'calendar', 'slack'})
        offline = operational_inventory([config], NOW, processes={})
        self.assertFalse(offline['services'][0]['process']['alive'])
        self.assertEqual(offline['services'][0]['data_freshness']['states']['fresh'], 1)

    def test_separate_process_writer_shares_the_runtime_ledger(self):
        writer = AwarenessService(scope=SCOPE, path=self.db, clock=lambda: NOW)
        self.addCleanup(writer.close)
        outcome = writer.observe_worker_result(WorkerResult(
            'r-11', 'w', 'blocked', 'Needs a decision.', evidence_refs=['w:log'], importance='high'))
        self.assertEqual(self.service.notice(outcome['notice']['notice_id'])['status'], 'pending')
        self.assertEqual(self.service.attention_view()['nudges'][0]['result_id'], 'r-11')


if __name__ == '__main__':
    unittest.main()
