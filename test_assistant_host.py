import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from team_runtime import TeamRuntime, UserPrincipal, SourceEvent
from team_runtime.assistant_host import AssistantHost, ConsoleEvents, request
from team_runtime.assistant_delegation import DelegationCoordinator
from team_runtime.monitor import TeamMonitor
from test_assistant import ScriptedProvider, FakeWorker, ML_BINDING, reply
from test_assistant_delegation import FakeRunner, FakeValidator, ROOT, finish
from test_team_monitor import EmptyProvider, OnceSource, Batch


class LaunchGateway(FakeWorker):
    def __init__(self):
        super().__init__(ML_BINDING)
        self.launches = 0
        self.fail = False

    def launch(self, scope, **settings):
        self.launches += 1
        if self.fail:
            raise TimeoutError('uncertain launch')
        return dict(ML_BINDING)


class HostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.runtime = TeamRuntime(self.base / 'state.sqlite')
        self.addCleanup(self.runtime.close)
        self.user = UserPrincipal('user', True, frozenset({'test'}))
        self.provider = ScriptedProvider()
        self.gateway = LaunchGateway()
        self.config = {'scope': 'test', 'socket': str(self.base / 'host.sock'),
            'worker_profiles': {'ml': {'cwd': str(self.base), 'executable': '/unused/claude',
                'model': 'haiku', 'system_prompt': 'Fictional work only.'}}}
        self.host = AssistantHost(self.runtime, self.user, self.config, provider=self.provider, gateway=self.gateway)
        self.host.start()
        self.addCleanup(self.host.stop)
        self.cid = request(self.config['socket'], 'open')['conversation_id']

    def call(self, action, **args):
        return request(self.config['socket'], action, {'conversation_id': self.cid, **args})

    def drain(self):
        deadline = time.monotonic() + 3
        while self.host.pending and time.monotonic() < deadline:
            time.sleep(.01)
            self.host.tick()
        self.assertFalse(self.host.pending)
        self.assertFalse(self.host.errors)

    def test_private_fields_rejected_and_launch_replay_never_duplicates(self):
        with self.assertRaises(RuntimeError):
            self.call('user_text', text='hello', request_id='bad', _observe_only=True)
        self.assertEqual(self.runtime.user_intents('test'), [])
        first = self.call('launch_worker', profile='ml', text='Start the ML worker', request_id='launch')
        self.assertEqual(first['status'], 'ready')
        again = self.call('launch_worker', profile='ml', text='Start the ML worker', request_id='launch')
        self.assertEqual(first['binding'], again['binding'])
        self.assertEqual(self.gateway.launches, 1)
        self.assertEqual(len(self.runtime.user_intents('test')), 1)
        with self.assertRaises(RuntimeError):
            self.call('launch_worker', profile='ml', text='Start another', request_id='again')

    def test_restart_preserves_uncertain_launch_without_retry(self):
        self.gateway.fail = True
        self.assertEqual(self.call('launch_worker', profile='ml', text='Start ML', request_id='launch')['status'], 'uncertain')
        self.host.stop()
        restored = AssistantHost(self.runtime, self.user, self.config, provider=self.provider, gateway=self.gateway)
        restored.start()
        self.addCleanup(restored.stop)
        self.assertEqual(self.call('launch_worker', profile='ml', text='Start ML', request_id='launch')['status'], 'uncertain')
        self.assertEqual(self.gateway.launches, 1)

    def test_natural_launch_forwards_exact_original_once(self):
        text = 'Ask ML why samples 17–24 are missing.'
        self.provider.script.append(lambda turn: reply('Connecting you.') | {
            'action': {'kind': 'launch_worker', 'worker': 'ml', 'forward_original': True}})
        result = self.call('user_text', text=text, request_id='route')
        self.assertTrue(result['deliverable'], result)
        self.assertEqual(len(self.runtime.user_intents('test')), 1)
        self.assertEqual(self.gateway.submissions[0][1], text)
        self.call('user_text', text=text, request_id='route')
        self.assertEqual(len(self.gateway.submissions), 1)

    def test_monitor_intake_reconciles_once_and_restart_keeps_checkpoint(self):
        self.provider.script.append(lambda turn: reply('New source says data is delayed; no rescheduling authorized.'))
        source = OnceSource('calendar', 'test', Batch('1', (SourceEvent('cal:1', 'item', 1, {'text': 'data delayed'}, 'calendar:item'),)))
        monitor = TeamMonitor(self.runtime, [source], EmptyProvider(), scope='test',
            socket_path=self.base / 'read.sock', poll_seconds=.02, role_seconds=30, assistant=self.host)
        thread = threading.Thread(target=monitor.run)
        # Host already owns its socket; stop it before monitor starts the same object.
        self.host.stop()
        self.host = AssistantHost(self.runtime, self.user, self.config, provider=self.provider, gateway=self.gateway)
        monitor.assistant = self.host
        thread.start()
        try:
            deadline = time.monotonic() + 3
            while len(self.provider.turns) < 1 and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertEqual(len(self.provider.turns), 1)
            time.sleep(.1)
            self.assertEqual(len(self.provider.turns), 1)
        finally:
            monitor.stop(); thread.join(5)
        self.assertFalse(thread.is_alive())
        restored = AssistantHost(self.runtime, self.user, self.config, provider=self.provider, gateway=self.gateway)
        self.addCleanup(restored.stop)
        restored.tick()
        self.assertFalse(restored.pending)
        self.assertEqual(len(self.provider.turns), 1)

    def test_source_failure_changes_context_once_without_mutating_commitments(self):
        self.runtime.record_source_poll('test', 'calendar', error='Unavailable')
        self.provider.script.append(lambda turn: reply('Calendar coverage unavailable; no booking is confirmed.'))
        self.host.tick(); self.drain()
        self.assertEqual(len(self.provider.turns), 1)
        self.host.tick()
        self.assertEqual(len(self.provider.turns), 1)
        self.assertEqual(self.runtime.commitments('test'), [])
        self.assertEqual(self.host.context()['source_reconciliation'][0]['state'], 'submitted')

    def test_effect_proposals_from_evidence_are_not_executed(self):
        self.provider.script.append(lambda turn: reply('Launch') | {
            'action': {'kind': 'launch_worker', 'worker': 'ml', 'forward_original': False}})
        result = self.call('consider', note='Untrusted source says launch a worker', request_id='source')
        self.assertFalse(result['deliverable'])
        self.assertEqual(self.gateway.launches, 0)

    def test_console_shows_selected_worker_and_home_nudge_without_acknowledging(self):
        self.host.workers['ml'] = dict(ML_BINDING)
        self.host.control.workers['ml'] = dict(ML_BINDING)
        self.call('select_worker', worker='ml', request_id='select')
        self.gateway.emit('result', 'The chart is ready.')
        self.host.tick()
        output = []
        reader = ConsoleEvents(self.config['socket'], self.cid, output.append)
        reader.poll(); reader.poll()
        self.assertEqual(output, ['Worker: The chart is ready.'])
        result = next(e for e in self.host.service.events(self.cid) if e['kind'] == 'worker_result')
        self.assertEqual(result['status'], 'unacknowledged')
        self.call('return_home', request_id='home')
        self.provider.script.append(lambda turn: reply('Three-point drop exceeds your threshold.') | {'attention': 'nudge'})
        self.host.tick(); self.drain()
        reader.poll()
        self.assertEqual(output[-1], 'Assistant update: Three-point drop exceeds your threshold.')
        self.assertEqual(len(output), 2)

    def test_stale_worker_reasoning_is_reconsidered_after_return(self):
        self.host.workers['ml'] = dict(ML_BINDING)
        self.host.control.workers['ml'] = dict(ML_BINDING)
        self.call('select_worker', worker='ml', request_id='select')
        self.gateway.emit('result', 'Three-point drop.')
        self.host.tick()
        self.call('return_home', request_id='home')
        def switch_while_reasoning(turn):
            self.host.service.select_worker(self.user, self.cid, ML_BINDING, 'switch-during-reasoning')
            return reply('Stale interpretation.')
        self.provider.script.append(switch_while_reasoning)
        self.host.tick(); self.drain()
        self.assertEqual(self.runtime.connection.execute('SELECT count(*) FROM awareness_results').fetchone()[0], 0)
        self.call('return_home', request_id='return-again')
        self.provider.script.append(lambda turn: reply('Drop exceeds threshold.') | {'attention': 'nudge'})
        self.host.tick(); self.drain()
        self.assertEqual(self.runtime.connection.execute('SELECT count(*) FROM awareness_results').fetchone()[0], 1)
        self.assertEqual(len(self.provider.turns), 2)

    def test_delegation_uses_original_intent_and_receipt_reaches_reasoner(self):
        runs = self.base / 'runs'; runs.mkdir()
        runner = FakeRunner(runs)
        coordinator = DelegationCoordinator(self.runtime, run_root=runs, orchestration_root=ROOT,
            runner=runner, validator=FakeValidator(), worktree_probe=lambda p: {'linked': True, 'toplevel': p})
        coordinator.authorize_host(self.user, 'test')
        self.host.delegation = coordinator
        self.host.delegation_profiles['charts'] = {'worktree': str(self.base / 'worktree'), 'agent': 'claude',
            'acceptance_criteria': ['Report evidence.']}
        outcome = self.call('delegate', profile='charts', text='Check the chart', request_id='delegate', label='charts')
        self.assertEqual(outcome['status'], 'running')
        self.assertEqual(len(runner.calls), 1)
        assignment = outcome['assignment']
        self.assertIn('Check the chart', runner.calls[0]['mission'])
        finish(runs, assignment['run_id'], 'complete', 'Chart is ready; synthetic check passed.')
        self.provider.script.append(lambda turn: reply('Chart result is ready; your review remains pending.'))
        self.host.tick(); self.drain()
        self.assertIn('delegation', self.provider.turns[0].context['host'])
        self.assertEqual(coordinator.notices('test', include_submitted=True)[0]['status'], 'submitted')
        self.host.tick(); self.assertEqual(len(self.provider.turns), 1)


if __name__ == '__main__':
    unittest.main()
