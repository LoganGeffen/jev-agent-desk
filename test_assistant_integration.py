import json
from pathlib import Path
import tempfile
import unittest

from team_runtime import TeamRuntime, UserPrincipal, SourceEvent
from team_runtime.assistant import AssistantService
from team_runtime.models import StaleRevision
from test_assistant import ScriptedProvider, FakeWorker, ML_BINDING, reply


class IntegrationBoundaries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime = TeamRuntime(Path(self.tmp.name) / 'state.sqlite')
        self.addCleanup(self.runtime.close)
        self.provider = ScriptedProvider()
        self.gateway = FakeWorker(ML_BINDING)
        self.service = AssistantService(self.runtime, self.provider, self.gateway)
        self.user = UserPrincipal('user', True, frozenset({'test'}))
        self.cid = self.service.open_conversation(self.user, 'test')['conversation_id']

    def test_superseded_trigger_cannot_borrow_newer_authority(self):
        old = self.service.observe_user_text(self.user, self.cid, 'Use live data', 'old', recipient='home', expected_generation=0)
        self.provider.script.append(lambda turn: reply('Synthetic only', [
            {'kind': 'correction', 'key': 'data', 'value': 'synthetic', 'expected_revision': 0}]))
        self.service.user_text(self.user, self.cid, 'Correction: synthetic only', 'new')
        event = self.service._event(self.cid, old['event_id'])
        result = self.service._run_backing(self.user, self.cid, event, 'old', user_authority=True)
        self.assertEqual(result['status'], 'stale')
        self.assertEqual(len(self.provider.turns), 1)
        self.assertEqual(self.runtime.decisions('test', 'data')[0]['value'], 'synthetic')

    def test_stale_recipient_admission_does_not_record_new_intent(self):
        self.service.select_worker(self.user, self.cid, ML_BINDING, 'select')
        count = len(self.runtime.user_intents('test'))
        with self.assertRaises(StaleRevision):
            self.service.user_text(self.user, self.cid, 'wrong target', 'stale',
                                   expected_recipient='home', expected_generation=0)
        self.assertEqual(len(self.runtime.user_intents('test')), count)
        self.assertFalse(self.gateway.submissions)

    def test_commitment_revision_survives_context_compaction_and_reopen(self):
        item = self.runtime.add_commitment(self.user, 'test', 'Review tomorrow morning', 'fixture:user')
        self.provider.script.append(lambda turn: reply('Review after three; not booked', [
            {'kind': 'revise_commitment', 'commitment_id': item['commitment_id'],
             'text': 'Intended review tomorrow after three; not booked', 'expected_revision': 1}]))
        result = self.service.user_text(self.user, self.cid, 'Make that after three, not booked', 'correct')
        self.assertTrue(result['deliverable'])
        reopened = AssistantService(self.runtime, self.provider, recent_limit=1)
        context = reopened.context_for(self.cid, self.user)
        self.assertEqual(context['team_context']['commitments'][0]['revision'], 2)
        self.assertIn('after three', context['team_context']['commitments'][0]['text'])
        self.provider.script.append(lambda turn: reply('Evidence cannot change your schedule', [
            {'kind': 'revise_commitment', 'commitment_id': item['commitment_id'],
             'text': 'Changed by a source', 'expected_revision': 2}]))
        self.service.consider(self.user, self.cid, 'Source proposes morning again', 'source-correction')
        self.assertEqual(self.runtime.commitments('test')[0]['revision'], 2)

    def test_natural_worker_action_forwards_original_once_without_new_intent(self):
        def dispatch(principal, conversation, trigger, action):
            self.service.select_worker(principal, self.cid, ML_BINDING, 'action-select')
            return self.service.forward_original(principal, self.cid, trigger, 'action-forward')
        self.service.action_handler = dispatch
        self.provider.script.append(lambda turn: reply('Connecting you') | {'action': {
            'kind': 'select_worker', 'worker': 'ml', 'forward_original': True}})
        text = 'Ask the ML worker what caused the chart anomaly.'
        result = self.service.user_text(self.user, self.cid, text, 'route')
        self.assertEqual(result['action_result']['status'], 'submitted')
        self.assertEqual(len(self.runtime.user_intents('test')), 1)
        forwarded = [e for e in self.service.events(self.cid) if e['kind'] == 'user_forward']
        self.assertEqual(forwarded[0]['text'], text)
        self.service.user_text(self.user, self.cid, text, 'route')
        self.assertEqual(len(self.gateway.submissions), 1)

    def test_result_arriving_during_inference_fences_obsolete_answer(self):
        self.service.select_worker(self.user, self.cid, ML_BINDING, 'select')
        self.service.return_home(self.user, self.cid, 'home')
        def obsolete(turn):
            self.gateway.emit('result', 'Rerun complete, three point drop')
            self.service.poll_workers(self.cid)
            return reply('No rerun result yet')
        def refreshed(turn):
            self.assertTrue(any(e['text'] == 'Rerun complete, three point drop' for e in turn.context['recent_events']))
            return reply('The worker now reports a three point drop')
        self.provider.script.extend([obsolete, refreshed])
        outcome = self.service.user_text(self.user, self.cid, 'Is the rerun done?', 'result-race')
        self.assertTrue(outcome['deliverable'])
        self.assertIn('now reports', outcome['reply'])
        old = next(e for e in self.service.events(self.cid) if e['text'] == 'No rerun result yet')
        self.assertEqual(old['status'], 'stale')
        self.assertEqual(len(self.runtime.user_intents('test')), 1)
        self.assertFalse(self.gateway.submissions)

    def test_native_observation_never_dispatches(self):
        self.service.observe_user_text(self.user, self.cid, 'Heard on native voice', 'observed', recipient='home', expected_generation=0)
        self.assertFalse(self.provider.turns)
        self.assertFalse(self.gateway.submissions)
        self.assertEqual(len(self.runtime.user_intents('test')), 1)

    def test_old_reply_cannot_be_new_speech_but_late_playback_is_preserved(self):
        self.provider.script.extend([lambda turn: reply('Old answer'), lambda turn: reply('New answer')])
        old = self.service.user_text(self.user, self.cid, 'First plan', 'one')
        rendition = self.service.record_rendition(self.cid, old['reply_event_id'], 'Old spoken answer', 'speech')
        self.service.record_playback(self.cid, rendition['event_id'], 'interrupted', 'stop')
        self.service.user_text(self.user, self.cid, 'Correction', 'two')
        with self.assertRaises(StaleRevision):
            self.service.record_rendition(self.cid, old['reply_event_id'], 'Old again', 'late')
        observed = self.service.observe_playback(self.cid, rendition['event_id'], 'completed', 'late-observation')
        self.assertTrue(observed['admission_violation'])
        self.assertEqual(self.service._event(self.cid, rendition['event_id'])['status'], 'interrupted')
        self.assertEqual(self.service._event(self.cid, observed['event_id'])['payload']['observed_state'], 'completed')

    def test_cursor_advance_and_recovery_of_committed_source_not_projected(self):
        self.service.select_worker(self.user, self.cid, ML_BINDING, 'select')
        original = self.gateway.poll
        self.gateway.poll = lambda binding, cursor: {'status': 'ok', 'cursor': '100', 'events': []}
        result = self.service.poll_workers(self.cid)[0]
        self.assertEqual(self.runtime.current_cursor('test', result['source_id']), '100')
        source = result['source_id']
        self.runtime.accept_batch('test', source, '100', '101', [SourceEvent(source + ':w101', 'w101', 1,
            {'kind': 'worker_result', 'text': 'Actual retained result after crash', 'target_id': ML_BINDING['target_id'],
             'generation': result['generation'], 'in_reply_to': None}, 'worker:retained')])
        self.gateway.poll = lambda binding, cursor: {'status': 'gone', 'cursor': cursor, 'events': []}
        self.service.poll_workers(self.cid)
        events = [e for e in self.service.events(self.cid) if e['kind'] == 'worker_result']
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['text'], 'Actual retained result after crash')
        self.service.poll_workers(self.cid)
        self.assertEqual(len([e for e in self.service.events(self.cid) if e['kind'] == 'worker_result']), 1)


if __name__ == '__main__':
    unittest.main()
