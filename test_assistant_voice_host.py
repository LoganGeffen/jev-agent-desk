import json
import unittest

import test_assistant_voice_integration as integration
from team_runtime.assistant_voice import NativeVoiceControls, VoiceCoordinationError
from team_runtime.assistant_voice_host import NativeVoiceObservationHost
from team_runtime.assistant_native_workers import NativeWorkerGateway


class NativeVoiceHostTests(unittest.TestCase):
    def setUp(self):
        self.fixture = integration.AssistantVoiceIntegrationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service = self.fixture.service
        self.backend = self.fixture.hardware.backend
        self.thread = self.fixture.hardware.targets[0].thread_id
        self.backend.socket_identity = (1, 2, 3)
        self.gateway = NativeWorkerGateway(self.fixture.runtime, self.backend, self.fixture.controller.driver)
        binding = self.gateway.bind(self.fixture.hardware.targets[0])
        self.assertNotIn('thread_id', binding)
        self.assertEqual(binding['target']['thread_id'], self.thread)
        self.service.gateway = self.gateway
        self.service.select_worker(self.fixture.principal, 'conversation', binding, 'select')
        self.recipient = self.service.conversation('conversation')['recipient']
        self.calls = []

        def request(path, action, arguments):
            self.calls.append(action)
            self.assertEqual(action, 'status')
            return {'ok': True, 'result': self.fixture.controller.status()}

        self.controls = NativeVoiceControls('/fixture', request=request)

    def host(self, **overrides):
        arguments = dict(conversation_id='conversation', backend=self.backend, controls=self.controls,
                         thread_id=self.thread, expected_recipient=self.recipient,
                         fence=self.fixture.fence, epoch='subscription-one', after_sequence=0)
        arguments.update(overrides)
        return NativeVoiceObservationHost(self.service, self.fixture.principal, **arguments)

    def transcript(self, role, text):
        self.backend.event('thread/realtime/transcript/done', self.thread, role=role, text=text)

    def test_same_service_records_native_input_and_explicit_durable_coverage(self):
        host = self.host()
        self.transcript('user', 'Leave the long rerun working.')
        self.transcript('assistant', 'The quality review remains pending.')
        result = host.tick()
        self.assertEqual(len(result['observations']), 2)
        self.assertEqual(result['status'], 'observing')
        self.assertEqual(result['playback_delivery'], 'unknown')
        self.assertEqual(result['backing_linkage'], 'unknown')
        self.assertFalse(any(method == 'thread/queue/add' for method, _ in self.backend.requests))
        self.assertEqual(self.fixture.provider.turns, [])
        self.assertIs(host.service.runtime, self.fixture.runtime)
        self.assertEqual(host.tick()['observations'], [])
        row = self.fixture.runtime.connection.execute('SELECT coverage FROM assistant_voice_coverage').fetchone()
        self.assertEqual(json.loads(row[0])['cursor'], result['cursor'])
        spoken = next(event for event in self.service.events('conversation') if event['kind'] == 'voice_utterance')
        self.assertIsNone(spoken['reply_to'])
        host.close()
        self.transcript('user', 'This is outside observer coverage.')
        self.assertEqual(host.tick()['observations'], [])
        self.assertEqual(set(self.calls), {'status'})
        self.assertTrue(self.backend.connected)

    def test_exact_worker_and_observed_start_are_required(self):
        with self.assertRaises(VoiceCoordinationError):
            self.host(thread_id='another-thread')
        host = self.host(after_sequence=len(self.backend.events))
        self.transcript('user', 'Do not attribute this without the observed start.')
        self.assertEqual(host.tick()['status'], 'coverage_gap')
        self.assertFalse(any(e['kind'] == 'user_text' for e in self.service.events('conversation')))

    def test_recipient_change_ends_coverage_before_ingestion(self):
        host = self.host()
        host.tick()
        self.service.return_home(self.fixture.principal, 'conversation', 'home')
        self.transcript('user', 'This must not become home input.')
        self.assertEqual(host.tick()['status'], 'coverage_gap')
        self.assertFalse(any(e['kind'] == 'user_text' for e in self.service.events('conversation')))

    def test_disconnect_is_terminal_and_epoch_cannot_be_reused(self):
        host = self.host()
        host.tick()
        self.backend.connected = False
        self.assertEqual(host.tick()['status'], 'coverage_gap')
        self.backend.connected = True
        self.transcript('user', 'A reconnect is not continuity proof.')
        self.assertEqual(host.tick()['observations'], [])
        with self.assertRaises(VoiceCoordinationError):
            self.host()
        boundary = len(self.backend.events)
        self.fixture.controller.switch('b')
        self.fixture.controller.switch('a')
        state = self.fixture.controller.status()
        fence = {'generation': state['generation'], 'session_id': state['audio']['session_id'],
                 'helper_identity': state['audio']['helper_identity']}
        # Skip the old closed event; the fresh subscription starts before its new start.
        start = next(e['_seq'] for e in self.backend.events if e['_seq'] > boundary
                     and e['method'] == 'thread/realtime/started'
                     and e['params']['threadId'] == self.thread)
        fresh = self.host(epoch='subscription-two', after_sequence=start - 1, fence=fence)
        self.transcript('user', 'Fresh observed epoch.')
        self.assertEqual(len(fresh.tick()['observations']), 1)


if __name__ == '__main__':
    unittest.main()
