import copy
from pathlib import Path
import threading
import unittest

from team_runtime.voice_switching import ControlService

from team_runtime.assistant_voice import AssistantVoiceBridge, NativeVoiceControls, NativeVoiceObserver, VoiceCoordinationError
import test_voice_transport as transport_tests


class ConversationFixture:
    def __init__(self):
        self.records = []
        self.calls = []
        self.pending = ['Review chart']

    def context_for(self, conversation, principal):
        return {'commitments': self.pending[:], 'events': copy.deepcopy(self.records[-10:])}

    def user_text(self, principal, conversation, text, request_id, **kwargs):
        self.calls.append(('dispatch', text, kwargs))
        return {'reply': 'Chart review is still pending.'}

    def observe_user_text(self, principal, conversation, text, request_id, **kwargs):
        self.calls.append(('observe', text, kwargs))
        return {'status': 'observed'}

    def _record(self, kind, text, request, **kwargs):
        for event in self.records:
            if event['request_id'] == request:
                return event
        event = {'event_id': str(len(self.records) + 1), 'kind': kind, 'text': text,
                 'request_id': request, **kwargs}
        self.records.append(event)
        return event

    def record_voice_utterance(self, conversation, text, request, **kwargs):
        return self._record('voice', text, request, **kwargs)

    def record_rendition(self, conversation, reply, text, request):
        return self._record('rendition', text, request, reply_to=reply)

    def record_playback(self, conversation, rendition, state, request):
        return self._record('playback', '', request, rendition=rendition, state=state)


class AssistantVoiceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = transport_tests.GuardedTransportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.controller = self.fixture.controller
        self.controller.start('a')
        self.control_calls = []

        def request(path, action, arguments):
            self.control_calls.append((action, copy.deepcopy(arguments)))
            result = self.controller.status() if action == 'status' else self.controller.audio_controls(**arguments)
            return {'ok': True, 'result': result}

        self.controls = NativeVoiceControls('/unused-private-fixture.sock', request=request)
        self.service = ConversationFixture()
        self.basis = {'recipient': 'home', 'recipient_generation': 1, 'mandate_revision': 1}
        self.bridge = AssistantVoiceBridge(self.service, object(), 'afternoon',
                                           basis=lambda: self.basis, controls=self.controls)
        state = self.controller.status()
        self.fence = {'generation': state['generation'], 'session_id': state['audio']['session_id'],
                      'helper_identity': state['audio']['helper_identity']}
        self.attached = self.bridge.attach(self.fence)
        self.connection = self.attached['connection']

    def rendition(self):
        self.bridge.backing_reply(self.connection, 'reply-1', basis=copy.deepcopy(self.basis))
        return self.bridge.rendition(self.connection, 'reply-1', 'The chart still needs your review.', 'rendition-1')

    def test_user_and_natural_rendition_share_context_without_acknowledgment(self):
        self.bridge.user_text(self.connection, 'What do I still owe?', 'input-1')
        event = self.rendition()
        self.assertEqual(self.service.calls[0], ('dispatch', 'What do I still owe?', {
            'modality': 'voice_transcript', 'expected_recipient': 'home', 'expected_generation': 1}))
        self.assertTrue(self.bridge.permit_playback(self.connection, event['event_id']))
        self.bridge.playback(self.connection, event['event_id'], 'started', 'started-1')
        result = self.bridge.playback(self.connection, event['event_id'], 'completed', 'completed-1')
        self.assertFalse(result['admission_violation'])
        self.assertEqual(self.service.pending, ['Review chart'])
        self.assertEqual(event['reply_to'], 'reply-1')
        self.assertFalse(any(row['kind'] == 'acknowledged' for row in self.service.records))

    def test_correction_blocks_old_rendition_but_retains_observed_wrong_speech(self):
        event = self.rendition()
        self.basis['mandate_revision'] = 2
        self.assertFalse(self.bridge.permit_playback(self.connection, event['event_id']))
        with self.assertRaises(VoiceCoordinationError):
            self.bridge.rendition(self.connection, 'reply-1', 'Old plan', 'stale')
        result = self.bridge.playback(self.connection, event['event_id'], 'started', 'late-actual-start')
        self.assertTrue(result['admission_violation'])
        self.assertEqual(self.service.records[-1]['state'], 'started')

    def test_native_observation_does_not_dispatch_second_worker_turn(self):
        connected = self.bridge.attach(self.fence, mode='native_observer')['connection']
        self.bridge.user_text(connected, 'Continue the rerun', 'native-input')
        self.assertEqual([call[0] for call in self.service.calls], ['observe'])
        self.assertEqual(self.service.calls[0][2]['recipient'], 'home')
        self.service.observe_user_text = None
        with self.assertRaises(VoiceCoordinationError):
            self.bridge.user_text(connected, 'Another native turn', 'native-input-2')
        self.assertEqual(len(self.service.calls), 1)

    def test_stop_speech_uses_exact_guard_and_never_interrupts_worker(self):
        event = self.rendition()
        self.bridge.playback(self.connection, event['event_id'], 'started', 'start')
        result = self.bridge.stop_speech(self.connection, 'stop')
        self.assertEqual(result['status'], 'applied')
        action, arguments = self.control_calls[-1]
        self.assertEqual(action, 'audio_controls')
        self.assertEqual(arguments, {**self.fence, 'controls': {'speakerSuppressed': True}})
        self.assertFalse(self.bridge.permit_playback(self.connection, event['event_id']))
        late = self.bridge.spontaneous(self.connection, 'The result is ready.', 'late')
        self.assertFalse(self.bridge.permit_playback(self.connection, late['event_id']))
        self.bridge.resume_speech(self.connection)
        self.assertFalse(self.bridge.permit_playback(self.connection, event['event_id']))
        self.assertTrue(self.bridge.permit_playback(self.connection, late['event_id']))
        self.assertFalse(any('interrupt' in method for method, _ in self.fixture.backend.requests))

    def test_reconnect_restores_context_but_rejects_old_events_and_changed_owner(self):
        event = self.rendition()
        old = self.connection
        result = self.bridge.disconnect(old)
        self.assertEqual(result['playback_delivery'], 'unknown')
        connected = self.bridge.attach(self.fence)
        self.assertIn('Review chart', connected['context']['commitments'])
        with self.assertRaises(VoiceCoordinationError):
            self.bridge.playback(old, event['event_id'], 'completed', 'late')
        self.basis['recipient'] = {'worker_id': 'ml-worker', 'pid': 42}
        self.basis['recipient_generation'] += 1
        with self.assertRaises(VoiceCoordinationError):
            self.bridge.user_text(connected['connection'], 'Wrong recipient', 'unsafe')
        self.assertEqual(self.service.calls, [])

    def test_wrong_native_media_fence_rejected_before_any_control(self):
        before = len(self.control_calls)
        with self.assertRaises(VoiceCoordinationError):
            self.bridge.attach({**self.fence, 'helper_identity': 'replacement'})
        self.assertEqual([kind for kind, _ in self.control_calls[before:]], ['status'])

    def test_control_failure_latches_and_never_retries_or_resumes(self):
        original = self.controls.request
        calls = []

        def uncertain(path, action, arguments):
            calls.append(action)
            if action == 'audio_controls':
                raise TimeoutError('acknowledgment missing')
            return original(path, action, arguments)

        self.controls.request = uncertain
        result = self.bridge.stop_speech(self.connection, 'stop')
        self.assertEqual(result['status'], 'uncertain')
        self.bridge.stop_speech(self.connection, 'again')
        self.assertEqual(calls, ['audio_controls'])
        with self.assertRaises(VoiceCoordinationError):
            self.bridge.resume_speech(self.connection)

    def test_controller_refusal_is_not_success(self):
        self.controls.request = lambda *args: {'ok': False, 'error': {'code': 'stale_audio_control'}}
        self.assertEqual(self.bridge.stop_speech(self.connection, 'stop')['status'], 'uncertain')

    def test_controls_use_existing_private_socket_protocol(self):
        path = Path(self.fixture.temp.name) / 'control.sock'
        control = ControlService(self.controller, path)
        self.addCleanup(control.close)

        def serve_two():
            for _ in range(2):
                connection, _ = control.server.accept()
                control._handle(connection)

        thread = threading.Thread(target=serve_two, daemon=True)
        thread.start()
        bridge = AssistantVoiceBridge(self.service, object(), 'afternoon', basis=lambda: self.basis,
                                       controls=NativeVoiceControls(path))
        connected = bridge.attach(self.fence)
        self.assertTrue(connected['controls_verified'])
        self.assertEqual(bridge.stop_speech(connected['connection'], 'socket-stop')['status'], 'applied')
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertTrue(self.controller.status()['audio']['controls']['speakerSuppressed'])

    def test_actual_late_playback_is_retained_without_reopening_admission(self):
        event = self.rendition()
        self.bridge.stop_speech(self.connection, 'stop')
        result = self.bridge.playback(self.connection, event['event_id'], 'completed', 'actual-late-completion')
        self.assertTrue(result['admission_violation'])
        self.assertEqual(self.service.records[-1]['state'], 'completed')
        self.assertFalse(self.bridge.permit_playback(self.connection, event['event_id']))

    def observer(self):
        connected = self.bridge.attach(self.fence, mode='native_observer')['connection']
        return NativeVoiceObserver(self.bridge, self.fixture.backend, connected,
                                   self.fixture.targets[0].thread_id, epoch='test-subscription-1',
                                   after_sequence=0)

    def test_native_ordered_transcripts_are_observed_once_without_redispatch(self):
        observer = self.observer()
        thread = self.fixture.targets[0].thread_id
        self.fixture.backend.event('thread/realtime/transcript/done', thread, role='user', text='Keep it running')
        self.fixture.backend.event('thread/realtime/transcript/done', thread, role='assistant', text='It is running.')
        result = observer.poll()
        self.assertEqual(result['status'], 'observing')
        self.assertEqual([row['role'] for row in result['observations']], ['user', 'assistant'])
        self.assertEqual([call[0] for call in self.service.calls], ['observe'])
        self.assertEqual(result['observations'][1]['backing_linkage'], 'unknown')
        self.assertEqual(result['observations'][1]['playback_delivery'], 'unknown')
        self.assertEqual(observer.poll()['observations'], [])

    def test_native_conflicting_start_closes_observation_epoch(self):
        observer = self.observer()
        observer.poll()
        thread = self.fixture.targets[0].thread_id
        self.fixture.backend.event('thread/realtime/started', thread, realtimeSessionId='replacement')
        self.fixture.backend.event('thread/realtime/transcript/done', thread, role='user', text='Do not deliver')
        self.assertEqual(observer.poll()['status'], 'coverage_gap')
        self.assertEqual(self.service.calls, [])
        self.assertEqual(observer.poll()['observations'], [])

    def test_native_sequence_gap_and_disconnect_are_explicit(self):
        observer = self.observer()
        observer.poll()
        self.fixture.backend.event('thread/realtime/transcript/done', self.fixture.targets[0].thread_id,
                                   role='user', text='Unattributed')
        self.fixture.backend.events[-1]['_seq'] += 1
        self.assertEqual(observer.poll()['coverage_gap'], 'Native event sequence gap')
        self.assertEqual(self.service.calls, [])
        observer2 = self.observer()
        self.fixture.backend.connected = False
        self.assertEqual(observer2.poll()['status'], 'coverage_gap')

    def test_native_adoption_without_observed_start_is_refused(self):
        connected = self.bridge.attach(self.fence, mode='native_observer')['connection']
        observer = NativeVoiceObserver(self.bridge, self.fixture.backend, connected,
                                       self.fixture.targets[0].thread_id, epoch='new-subscription',
                                       after_sequence=len(self.fixture.backend.events))
        self.fixture.backend.event('thread/realtime/transcript/done', self.fixture.targets[0].thread_id,
                                   role='user', text='Not safely attributed')
        self.assertEqual(observer.poll()['status'], 'coverage_gap')
        self.assertEqual(self.service.calls, [])

    def test_native_event_capture_does_not_confer_commitment_authority(self):
        event = self.bridge.spontaneous(self.connection, 'I scheduled it for three.', 'spoken-mistake')
        self.assertEqual(event['kind'], 'voice')
        self.assertEqual(self.service.pending, ['Review chart'])
        self.assertEqual(self.service.calls, [])


if __name__ == '__main__':
    unittest.main()
