import copy
from pathlib import Path
import tempfile
import unittest

from team_runtime.assistant import AssistantService
from team_runtime.assistant_voice import AssistantVoiceBridge, NativeVoiceControls, NativeVoiceObserver, VoiceCoordinationError
from team_runtime.models import UserPrincipal
from team_runtime.runtime import TeamRuntime
import test_voice_transport as transport_tests


class ScriptedReasoner:
    def __init__(self):
        self.turns = []
        self.changes = []

    def respond(self, turn):
        self.turns.append(turn)
        changes, self.changes = self.changes, []
        return {'reply': 'The chart review remains pending.', 'changes': changes, 'evidence_refs': []}


class CountingWorker:
    def __init__(self):
        self.submissions = []

    def inspect(self, binding):
        return {'status': 'live', 'binding': binding}

    def submit(self, binding, text, operation_id):
        self.submissions.append((binding, text, operation_id))
        return {'status': 'submitted'}

    def poll(self, binding, cursor):
        return {'status': 'ok', 'cursor': cursor, 'events': []}


class AssistantVoiceIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.hardware = transport_tests.GuardedTransportTests()
        self.hardware.setUp()
        self.addCleanup(self.hardware.doCleanups)
        self.controller = self.hardware.controller
        self.controller.start('a')
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'team.db'
        self.runtime = TeamRuntime(self.path)
        self.addCleanup(lambda: self.runtime.close())
        self.provider = ScriptedReasoner()
        self.worker = CountingWorker()
        self.principal = UserPrincipal('fixture-user', True, frozenset({'afternoon'}))
        self.service = AssistantService(self.runtime, self.provider, self.worker)
        self.service.open_conversation(self.principal, 'afternoon', 'conversation')

        def request(path, action, arguments):
            result = self.controller.status() if action == 'status' else self.controller.audio_controls(**arguments)
            return {'ok': True, 'result': result}

        self.controls = NativeVoiceControls('/synthetic-controller', request=request)
        self.bridge = self.make_bridge()
        state = self.controller.status()
        self.fence = {'generation': state['generation'], 'session_id': state['audio']['session_id'],
                      'helper_identity': state['audio']['helper_identity']}
        self.connection = self.bridge.attach(self.fence)['connection']

    def basis(self):
        conversation = self.service.conversation('conversation')
        return {'recipient': conversation['recipient'],
                'recipient_generation': conversation['recipient_generation'] or 0,
                'mandate_revision': self.runtime.mandate_revision(conversation['scope'])}

    def make_bridge(self):
        return AssistantVoiceBridge(self.service, self.principal, 'conversation',
                                    basis=self.basis, controls=self.controls)

    def generated_answer(self):
        self.provider.changes = [{'kind': 'commitment', 'text': 'Review the chart'}]
        result = self.bridge.user_text(self.connection, 'Please remind me to review the chart.', 'input-1')
        self.assertEqual(result['status'], 'answered')
        self.bridge.backing_reply(self.connection, result['reply_event_id'], basis=copy.deepcopy(self.basis()))
        rendition = self.bridge.rendition(self.connection, result['reply_event_id'],
                                          'You still need to review the chart.', 'spoken-1')
        return result, rendition

    def test_actual_core_voice_input_commitment_and_rendition_are_one_exchange(self):
        reply, rendition = self.generated_answer()
        events = self.service.events('conversation')
        original = next(event for event in events if event['kind'] == 'user_text')
        spoken = next(event for event in events if event['event_id'] == rendition['event_id'])
        self.assertEqual(original['payload']['modality'], 'voice_transcript')
        self.assertEqual(original['text'], 'Please remind me to review the chart.')
        self.assertEqual(spoken['reply_to'], reply['reply_event_id'])
        self.assertEqual(len(self.runtime.commitments('afternoon')), 1)
        self.bridge.playback(self.connection, rendition['event_id'], 'started', 'started')
        self.bridge.playback(self.connection, rendition['event_id'], 'completed', 'completed')
        self.assertFalse(any(event['kind'] == 'acknowledgment' for event in self.service.events('conversation')))
        self.assertEqual(len(self.runtime.commitments('afternoon')), 1)

    def test_native_worker_input_is_recorded_once_without_another_dispatch(self):
        binding = {'target_id': 'worker-a', 'thread_id': self.hardware.targets[0].thread_id, 'process': 'fixture:1'}
        self.service.select_worker(self.principal, 'conversation', binding, 'select-worker')
        self.connection = self.bridge.attach(self.fence, mode='native_observer')['connection']
        observer = NativeVoiceObserver(self.bridge, self.hardware.backend, self.connection,
                                       binding['thread_id'], epoch='continuous-subscription', after_sequence=0)
        self.hardware.backend.event('thread/realtime/transcript/done', binding['thread_id'], role='user',
                                    text='Keep samples 17–24 excluded and leave the rerun working.')
        self.hardware.backend.event('thread/realtime/transcript/done', binding['thread_id'], role='assistant',
                                    text='Those samples were excluded after the calibration anomaly.')
        result = observer.poll()
        self.assertEqual(result['status'], 'observing')
        self.assertEqual(self.provider.turns, [])
        self.assertEqual(self.worker.submissions, [])
        self.assertEqual(observer.poll()['observations'], [])
        events = self.service.events('conversation')
        users = [event for event in events if event['kind'] == 'user_text']
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]['recipient_target_id'], 'worker-a')
        self.assertEqual(len(self.runtime.user_intents('afternoon')), 1)
        self.assertEqual(next(event for event in events if event['kind'] == 'voice_utterance')['reply_to'], None)

    def test_correction_rejects_old_rendition_but_keeps_late_actual_playback(self):
        reply, rendition = self.generated_answer()
        self.bridge.playback(self.connection, rendition['event_id'], 'started', 'started')
        self.bridge.stop_speech(self.connection, 'stop')
        self.provider.changes = [{'kind': 'correction', 'key': 'internal_review', 'value': 'after three',
                                  'expected_revision': 0}]
        self.bridge.user_text(self.connection, 'Move the internal review after three.', 'correction')
        with self.assertRaises(VoiceCoordinationError):
            self.bridge.rendition(self.connection, reply['reply_event_id'], 'Old advice', 'stale-rendition')
        observed = self.bridge.playback(self.connection, rendition['event_id'], 'completed', 'late-observation')
        self.assertTrue(observed['admission_violation'])
        self.assertFalse(self.bridge.permit_playback(self.connection, rendition['event_id']))
        events = self.service.events('conversation')
        original = next(event for event in events if event['event_id'] == rendition['event_id'])
        late = next(event for event in events if event['kind'] == 'playback_observation'
                    and event['payload']['request_id'] == 'late-observation')
        self.assertEqual(original['status'], 'interrupted')
        self.assertEqual(late['payload']['observed_state'], 'completed')
        self.assertTrue(late['payload']['admission_violation'])
        self.assertEqual(self.runtime.decisions('afternoon', 'internal_review')[0]['value'], 'after three')
        self.assertEqual(len(self.runtime.commitments('afternoon')), 1)

    def test_restart_rehydrates_durable_context_without_replaying_old_voice_epoch(self):
        _, rendition = self.generated_answer()
        self.bridge.playback(self.connection, rendition['event_id'], 'started', 'started')
        old_connection = self.connection
        self.bridge.disconnect(old_connection)
        self.runtime.close()
        self.runtime = TeamRuntime(self.path)
        self.service = AssistantService(self.runtime, self.provider, self.worker)
        self.bridge = self.make_bridge()
        attached = self.bridge.attach(self.fence)
        self.assertNotEqual(attached['connection'], old_connection)
        self.assertIn('Review the chart', str(attached['context']))
        with self.assertRaises(VoiceCoordinationError):
            self.bridge.playback(old_connection, rendition['event_id'], 'completed', 'late-old-epoch')
        self.assertFalse(self.bridge.permit_playback(attached['connection'], rendition['event_id']))
        self.assertEqual(len(self.provider.turns), 1)
        self.assertEqual(self.worker.submissions, [])


if __name__ == '__main__':
    unittest.main()
