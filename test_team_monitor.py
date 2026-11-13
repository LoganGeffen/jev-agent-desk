from __future__ import annotations

import json
import multiprocessing
import os
import signal
import socket
import stat
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass
from pathlib import Path

from team_runtime.models import Finding, RoleResult, SourceEvent
from team_runtime.monitor import TeamMonitor
from team_runtime.runtime import TeamRuntime
from team_runtime.scheduler import TeamScheduler


@dataclass(frozen=True)
class Batch:
    cursor: str
    events: tuple[SourceEvent, ...]


class OnceSource:
    def __init__(self, source_id: str, scope: str, batch: Batch | None):
        self.source_id = source_id
        self.scope = scope
        self.batch = batch
        self.calls = 0
        self._lock = threading.Lock()

    def poll(self, cursor):
        with self._lock:
            self.calls += 1
        return self.batch if cursor is None else None


class RecordingProvider:
    def __init__(self, failing_role: str | None = None):
        self.failing_role = failing_role
        self.roles = []
        self._lock = threading.Lock()

    def run(self, role, context):
        with self._lock:
            self.roles.append(role)
        if role == self.failing_role:
            raise RuntimeError('private provider detail')
        return RoleResult(
            f'{role} processed {len(context.pending_events)} events.',
            followup_reviewed_refs=[unit['ref'] for unit in context.followup_evidence],
            findings=(Finding(f'{role} observed evidence.', tuple(
                event['evidence_ref'] for event in context.pending_events
            )),),
        )


class BlockingProvider(RecordingProvider):
    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def run(self, role, context):
        with self._lock:
            self.roles.append(role)
            if len(self.roles) == 2:
                self.entered.set()
        if not self.release.wait(5):
            raise TimeoutError('test release was not signaled')
        return RoleResult(f'{role} complete.', followup_reviewed_refs=[unit['ref'] for unit in context.followup_evidence])


class EmptyProvider:
    def run(self, role, context):
        return RoleResult(f'{role} complete.', followup_reviewed_refs=[unit['ref'] for unit in context.followup_evidence])


class EmptySource:
    def __init__(self, scope):
        self.source_id = 'empty'
        self.scope = scope

    def poll(self, cursor):
        return None


def run_cli_child(config_path: str) -> None:
    from team_runtime.cli import run_service

    run_service(
        Path(config_path),
        source_factory=lambda config: (EmptySource(config['scope']),),
        provider_factory=lambda _timeout: EmptyProvider(),
    )


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError('condition was not reached before timeout')


def socket_request(path: Path, payload: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(2)
        client.connect(str(path))
        client.sendall(json.dumps(payload).encode() + b'\n')
        response = bytearray()
        while b'\n' not in response:
            response.extend(client.recv(65536))
    return json.loads(bytes(response).split(b'\n', 1)[0])


class MonitorCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = self.root / 'team.sqlite3'
        self.socket = self.root / 'state' / 'team.sock'

    @staticmethod
    def event(event_id='event-1'):
        return SourceEvent(event_id, 'item', 1, {'text': 'source evidence'}, f'source:{event_id}')

    def start_monitor(self, runtime, source, provider, **overrides):
        options = dict(
            scope='project', socket_path=self.socket, poll_seconds=0.02,
            role_seconds=60, max_workers=2,
        )
        options.update(overrides)
        monitor = TeamMonitor(runtime, (source,), provider, **options)
        thread = threading.Thread(target=monitor.run, name='test-team-monitor')
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(monitor.stop)
        return monitor, thread


class ContinuousServiceTests(MonitorCase):
    def test_production_scheduler_bounds_backfill_without_losing_unreviewed_events(self):
        runtime = TeamRuntime(self.db); self.addCleanup(runtime.close)
        batches = []
        class Provider:
            def run(self, role, context):
                batches.append(len(context.pending_events))
                return RoleResult('reviewed', followup_reviewed_refs=[u['ref'] for u in context.followup_evidence])
        monitor = TeamMonitor(runtime, (), Provider(), scope='project', socket_path=self.socket,
                              poll_seconds=60, role_seconds=300)
        self.addCleanup(monitor.scheduler.close)
        runtime.ensure_responsibility('awareness', 'project', 'awareness', 300, 0)
        runtime.accept_batch('project', 'history', None, '1', tuple(
            SourceEvent(str(i), str(i), 1, {'text': 'Original evidence ' + str(i), 'timestamp': 1700000000 + i}, 'original:' + str(i))
            for i in range(40)))
        for _ in range(5):
            monitor.scheduler.run_due()
        self.assertEqual(batches, [8] * 5)
        self.assertEqual(runtime.pending_events('project'), [])

    def test_polling_socket_and_status_continue_during_bounded_nonoverlapping_roles(self):
        runtime = TeamRuntime(self.db)
        self.addCleanup(runtime.close)
        source = OnceSource('git', 'project', Batch('1', (self.event(),)))
        provider = BlockingProvider()
        monitor, thread = self.start_monitor(runtime, source, provider, role_seconds=0.01)
        self.addCleanup(provider.release.set)

        self.assertTrue(provider.entered.wait(3))
        wait_for(lambda: source.calls >= 3)
        self.assertEqual(len(runtime.tasks('project')), 2)
        self.assertEqual(stat.S_IMODE(self.socket.stat().st_mode), 0o600)

        status = socket_request(self.socket, {'tool': 'team_status', 'scope': 'project'})['result']
        self.assertGreaterEqual(status['sources'][0]['poll_count'], 3)
        self.assertEqual({task['status'] for task in status['tasks']}, {'running'})
        denied = socket_request(self.socket, {'tool': 'team_context', 'scope': 'other'})
        self.assertEqual(denied, {'error': 'scope denied'})

        response = []
        with runtime.lock:
            reader = threading.Thread(target=lambda: response.append(
                socket_request(self.socket, {'tool': 'team_context', 'scope': 'project'})
            ))
            reader.start()
            time.sleep(0.05)
            self.assertTrue(reader.is_alive())
        reader.join(2)
        self.assertEqual(response[0]['result']['scope'], 'project')

        provider.release.set()
        wait_for(lambda: not runtime.pending_events('project'))
        monitor.stop()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(sorted(provider.roles), ['awareness', 'task_coordination'])
        self.assertFalse(self.socket.exists())

    def test_one_source_failure_rolls_back_its_batch_without_blocking_another_source(self):
        runtime = TeamRuntime(self.db)
        self.addCleanup(runtime.close)
        first = self.event('duplicate')
        changed = SourceEvent('duplicate', 'item', 1, {'text': 'changed'}, 'source:duplicate')
        bad = OnceSource('bad', 'project', Batch('bad-1', (first, changed)))
        good = OnceSource('good', 'project', Batch('good-1', (self.event('good'),)))
        monitor = TeamMonitor(
            runtime, (bad, good), EmptyProvider(), scope='project', socket_path=self.socket,
            poll_seconds=1, role_seconds=60,
        )
        self.addCleanup(monitor.scheduler.close)

        monitor._poll_sources()

        self.assertIsNone(runtime.current_cursor('project', 'bad'))
        self.assertEqual(runtime.current_cursor('project', 'good'), 'good-1')
        self.assertEqual([event['event_id'] for event in runtime.pending_events('project')], ['good'])
        statuses = {item['source_id']: item for item in runtime.source_statuses('project')}
        self.assertEqual(statuses['bad']['last_error'], 'IntakeConflict')
        self.assertIsNone(statuses['good']['last_error'])


class DurableProgressTests(MonitorCase):
    def test_provider_failure_leaves_role_evidence_unconsumed_then_restart_finishes_only_that_role(self):
        runtime = TeamRuntime(self.db)
        source = OnceSource('git', 'project', Batch('1', (self.event(),)))
        first_provider = RecordingProvider(failing_role='awareness')
        first, thread = self.start_monitor(runtime, source, first_provider)
        wait_for(lambda: len(runtime.tasks('project')) == 2 and all(
            task['status'] != 'running' for task in runtime.tasks('project')
        ))
        first.stop()
        thread.join(5)

        progress = {item['role']: item for item in runtime.status('project')['role_progress']}
        self.assertEqual(progress['awareness']['consumed_events'], 0)
        self.assertEqual(progress['task_coordination']['consumed_events'], 1)
        self.assertEqual([event['event_id'] for event in runtime.pending_events('project')], ['event-1'])
        holes = runtime.holes('project')
        self.assertIn('RuntimeError', holes[0]['description'])
        self.assertNotIn('private provider detail', holes[0]['description'])
        runtime.close()

        reopened = TeamRuntime(self.db)
        self.addCleanup(reopened.close)
        second_provider = RecordingProvider()
        second, second_thread = self.start_monitor(reopened, source, second_provider)
        wait_for(lambda: not reopened.pending_events('project'))
        second.stop()
        second_thread.join(5)

        self.assertEqual(second_provider.roles, ['awareness'])
        progress = {item['role']: item for item in reopened.status('project')['role_progress']}
        self.assertEqual({item['consumed_events'] for item in progress.values()}, {1})

    def test_restart_marks_abandoned_runs_interrupted_and_replays_their_frozen_evidence(self):
        runtime = TeamRuntime(self.db)
        for role in ('awareness', 'task_coordination'):
            runtime.ensure_responsibility(role, 'project', role, 60, 0)
        runtime.accept_batch('project', 'git', None, '1', (self.event(),))
        abandoned = runtime.schedule_due(require_events=True)
        self.assertEqual(len(abandoned), 2)
        runtime.close()

        reopened = TeamRuntime(self.db)
        self.addCleanup(reopened.close)
        provider = RecordingProvider()
        scheduler = TeamScheduler(reopened, provider)
        self.addCleanup(scheduler.close)
        outcomes = scheduler.run_due()

        self.assertEqual(len(outcomes), 2)
        self.assertFalse(reopened.pending_events('project'))
        statuses = [task['status'] for task in reopened.tasks('project')]
        self.assertEqual(statuses.count('interrupted'), 2)
        self.assertEqual(statuses.count('complete'), 2)


class ProcessLifecycleTests(MonitorCase):
    def test_cli_sigterm_shutdown_removes_socket_and_allows_restart(self):
        config = self.root / 'monitor.json'
        config.write_text(json.dumps({
            'db': str(self.db),
            'socket': str(self.socket),
            'scope': 'project',
            'poll_seconds': 0.02,
            'role_seconds': 60,
            'provider_timeout': 1,
            'sources': [{'kind': 'fake'}],
        }))
        context = multiprocessing.get_context('fork')

        for _ in range(2):
            process = context.Process(target=run_cli_child, args=(str(config),))
            process.start()
            self.addCleanup(lambda item=process: item.kill() if item.is_alive() else None)
            wait_for(self.socket.exists)
            os.kill(process.pid, signal.SIGTERM)
            process.join(5)
            self.assertEqual(process.exitcode, 0)
            self.assertFalse(self.socket.exists())


if __name__ == '__main__':
    unittest.main()
