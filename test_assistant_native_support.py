from pathlib import Path
import tempfile
import unittest
import time

from team_runtime.assistant_native_support import NativeContextSupport, NativeSupportHost
from team_runtime.assistant_voice import NativeVoiceControls
from team_runtime.assistant_native_workers import NativeWorkerGateway
from team_runtime.runtime import TeamRuntime
import test_voice_transport as transport


class NativeContextSupportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = transport.GuardedTransportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.runtime = TeamRuntime(Path(self.directory.name) / 'support.db')
        self.addCleanup(self.runtime.close)
        self.backend = self.fixture.backend
        self.backend.socket_identity = (1, 2, 3)
        self.gateway = NativeWorkerGateway(self.runtime, self.backend, self.fixture.controller.driver)
        self.binding = self.gateway.bind(self.fixture.targets[0])
        self.calls = []
        self.fail = False

        original = self.backend.call

        def call(method, arguments, **kwargs):
            if method not in ('thread/inject_items', 'thread/realtime/appendText'):
                return original(method, arguments, **kwargs)
            self.calls.append((method, arguments))
            if self.fail:
                raise TimeoutError('ack lost')
            return {}

        self.backend.call = call
        self.snapshot = {'commitments': [{'text': 'Review fictional sample', 'status': 'pending'}],
                         'coverage': 'calendar unavailable'}

    def adapter(self):
        return NativeContextSupport(self.runtime, self.gateway, self.binding, scope='fixture',
                                    context=lambda: self.snapshot, interval=0)

    def test_session_scan_timestamp_does_not_inject_duplicate_but_identity_change_does(self):
        self.snapshot['live_sessions'] = {'observed_at': 1, 'coverage': 'observed', 'sessions': [{'thread_id': 'first'}]}
        adapter = self.adapter()
        adapter.tick()
        self.snapshot['live_sessions']['observed_at'] = 2
        adapter.tick()
        self.assertEqual(len(self.calls), 1)
        self.snapshot['live_sessions']['sessions'][0]['thread_id'] = 'replacement'
        adapter.tick()
        self.assertEqual(len(self.calls), 2)

    def test_history_only_exact_binding_dedup_and_changed_context(self):
        adapter = self.adapter()
        self.assertEqual(adapter.tick()['status'], 'context_queued')
        method, arguments = self.calls[0]
        self.assertEqual(method, 'thread/inject_items')
        self.assertEqual(arguments['threadId'], self.binding['target']['thread_id'])
        self.assertEqual(arguments['items'][0]['role'], 'developer')
        self.assertIn('calendar unavailable', arguments['items'][0]['content'][0]['text'])
        self.assertEqual(adapter.status()['realtime_context'], 'not_updated')
        self.adapter().tick()
        self.assertEqual(len(self.calls), 1)
        self.snapshot['coverage'] = 'calendar current'
        adapter.tick()
        self.assertEqual(len(self.calls), 2)
        delta = self.calls[-1][1]['items'][0]['content'][0]['text']
        self.assertIn('calendar current', delta)
        self.assertNotIn('Review fictional sample', delta)
        self.assertIn('changes', delta)

    def test_lost_ack_blocks_retries_even_after_restart_and_new_snapshot(self):
        self.fail = True
        self.assertEqual(self.adapter().tick()['status'], 'uncertain')
        self.snapshot['coverage'] = 'different snapshot'
        self.assertEqual(self.adapter().tick()['status'], 'uncertain')
        self.assertEqual(len(self.calls), 1)

    def test_host_waits_for_new_explicit_start_and_updates_both_contexts_only(self):
        controller = self.fixture.controller
        controller._quiet_now = lambda: False
        self.backend.last_speaking = lambda target: time.monotonic() - 60
        actions = []

        def request(path, action, arguments):
            actions.append(action)
            result = controller.status() if action == 'status' else controller.publish_context(**arguments)
            return {'ok': True, 'result': result}

        host = NativeSupportHost(self.adapter(), NativeVoiceControls('/fixture', request=request), enable_realtime=True)
        self.assertEqual(host.tick()['realtime']['status'], 'awaiting_explicit_new_home_start')
        controller.start('a')
        self.assertEqual(host.tick()['realtime']['status'], 'context_submitted')
        self.assertEqual([method for method, _ in self.calls],
                         ['thread/inject_items', 'thread/realtime/appendText'])
        self.assertEqual(set(actions), {'status', 'publish_context'})
        late_host = NativeSupportHost(self.adapter(), NativeVoiceControls('/fixture', request=request), enable_realtime=True)
        self.assertEqual(late_host.tick()['realtime']['status'], 'awaiting_explicit_new_home_start')
        self.assertEqual(len(self.calls), 2)

    def transcript_host(self, observed):
        def request(path, action, arguments):
            self.assertEqual(action, 'status')
            return {'ok': True, 'result': self.fixture.controller.status()}

        return NativeSupportHost(self.adapter(), NativeVoiceControls('/fixture', request=request),
                                 transcript_callback=observed.append)

    def test_original_role_transcripts_only_after_observed_start_without_redispatch(self):
        observed = []
        host = self.transcript_host(observed)
        self.fixture.controller.start('a')
        thread = self.binding['target']['thread_id']
        self.backend.event('thread/realtime/transcript/done', thread, role='user', text='Keep sample 17 excluded.')
        self.backend.event('thread/realtime/transcript/done', thread, role='assistant', text='The rerun is pending.')
        self.backend.event('item/completed', thread, item={'type': 'userMessage',
                           'text': '<realtime_delegation><input>invented summary</input></realtime_delegation>'})
        self.assertEqual(host.tick()['transcript']['status'], 'observing')
        self.assertEqual([event['role'] for event in observed], ['user', 'assistant'])
        self.assertEqual(observed[0]['text'], 'Keep sample 17 excluded.')
        self.assertEqual(observed[0]['binding'], self.binding)
        self.assertNotEqual(observed[0]['source_ref'], observed[1]['source_ref'])
        host.tick()
        self.assertEqual(len(observed), 2)
        self.assertEqual([method for method, _ in self.calls], ['thread/inject_items'])

    def test_existing_session_and_missing_role_never_gain_authority(self):
        self.fixture.controller.start('a')
        observed = []
        host = self.transcript_host(observed)
        thread = self.binding['target']['thread_id']
        self.backend.event('thread/realtime/transcript/done', thread, role='user', text='Missing start coverage')
        host.tick()
        self.assertEqual(observed, [])
        self.fixture.controller.switch('b')
        self.fixture.controller.switch('a')
        host.tick()
        self.backend.event('thread/realtime/transcript/done', thread, text='Missing role')
        self.assertEqual(host.tick()['transcript']['status'], 'coverage_gap')
        self.assertEqual(observed, [])

    def test_delayed_home_readiness_and_new_start_recover_observation(self):
        observed = []
        host = self.transcript_host(observed)
        request = host.observer.controls.request
        host.observer.controls.request = lambda *args: {'ok': True, 'result': {'status': 'conflict'}}
        self.fixture.controller.start('a')
        self.assertEqual(host.observer.poll()['status'], 'awaiting_home_start')
        host.observer.controls.request = request
        self.assertEqual(host.observer.poll()['status'], 'observing')
        thread = self.binding['target']['thread_id']
        self.backend.event('thread/realtime/transcript/done', thread, text='Missing role')
        self.assertEqual(host.observer.poll()['status'], 'coverage_gap')
        old_epoch = host.observer.epoch
        self.fixture.controller.switch('b')
        self.fixture.controller.switch('a')
        self.backend.event('thread/realtime/transcript/done', thread, role='user', text='Fresh original')
        self.assertEqual(host.observer.poll()['status'], 'observing')
        self.assertNotEqual(host.observer.epoch, old_epoch)
        self.assertEqual([e['text'] for e in observed], ['Fresh original'])

    def test_observer_disconnect_is_terminal(self):
        observed = []
        host = self.transcript_host(observed)
        self.fixture.controller.start('a')
        host.tick()
        self.backend.connected = False
        host.observer.poll()
        self.backend.connected = True
        self.backend.event('thread/realtime/transcript/done', self.binding['target']['thread_id'],
                           role='user', text='After disconnected gap')
        self.assertEqual(host.observer.poll()['status'], 'coverage_gap')
        self.assertEqual(observed, [])

    def test_realtime_disabled_by_default_without_any_controller_requests(self):
        def forbidden(*args, **kwargs):
            self.fail('Disabled realtime contacted the controller')

        host = NativeSupportHost(self.adapter(), NativeVoiceControls('/fixture', request=forbidden))
        self.assertEqual(host.tick()['realtime']['status'], 'disabled_requires_physical_acceptance')
        self.assertEqual([method for method, _ in self.calls], ['thread/inject_items'])

    def test_changed_backend_identity_and_oversized_context_cannot_inject(self):
        self.backend.socket_identity = (4, 5, 6)
        with self.assertRaises(Exception):
            self.adapter().tick()
        self.assertEqual(self.calls, [])
        self.snapshot = {'large': 'x' * 16001}
        with self.assertRaises(ValueError):
            self.adapter().tick()
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
