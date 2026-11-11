import json
from pathlib import Path
import tempfile
import unittest

from team_runtime import TeamRuntime, UserPrincipal, SourceEvent
from team_runtime.assistant_host import AssistantHost
from team_runtime.assistant_native_state import NativeConversationState
from team_runtime.models import StaleRevision
from test_assistant import ScriptedProvider


class NativeStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.runtime = TeamRuntime(root / 'state.sqlite')
        self.addCleanup(self.runtime.close)
        self.user = UserPrincipal('original-user', True, frozenset({'work'}))
        self.provider = ScriptedProvider()
        self.config = {'scope': 'work', 'socket': str(root / 'assistant.sock'),
            'native': {'thread_id': 'native-home', 'source_id': 'native-users', 'conversation_id': 'central'}}
        self.host = AssistantHost(self.runtime, self.user, self.config, provider=self.provider)
        self.addCleanup(self.host.stop)
        self.state = self.host.native_state
        self.state.refresh = lambda: None

    def capture(self, number, text, thread='native-home'):
        source = 'native-users'
        old = self.runtime.current_cursor('work', source)
        self.runtime.accept_batch('work', source, old, str(number), [SourceEvent(str(number), str(number), 1,
            {'kind': 'native_user_text', 'text': text}, f'native-user:{thread}/turn{number}/item/0')], _user_principal=self.user)

    def test_observation_reuses_authority_and_never_runs_second_reasoner(self):
        self.capture(1, 'Remind me to review the chart')
        self.host.tick()
        self.host.tick()
        self.assertEqual(len(self.runtime.user_intents('work')), 1)
        self.assertEqual(len(self.host.service.events('central')), 1)
        self.assertFalse(self.provider.turns)
        with self.assertRaisesRegex(ValueError, 'existing native'):
            self.host.control.dispatch('user_text', {'conversation_id': 'central', 'text': 'hello', 'request_id': 'bad'})
        view = self.host.read_view()
        self.assertEqual(view['current_original_event']['payload']['native_thread_id'], 'native-home')

    def test_current_native_reconciliation_and_restart_preserve_commitment(self):
        self.capture(1, 'Remind me to review the chart')
        self.host.tick()
        event = self.state.view()['current_original_event']
        args = {'event_id': event['event_id'], 'basis_revision': event['basis_revision'],
                'changes': [{'kind': 'commitment', 'text': 'Review chart'}], 'request_id': 'reconcile'}
        self.assertEqual(self.host.control.dispatch('native_commit', args)['status'], 'applied')
        self.host.control.dispatch('native_commit', args)
        self.assertEqual(len(self.runtime.commitments('work')), 1)
        restored = NativeConversationState(self.host.service, self.user,
            {**self.config['native'], 'scope': 'work', 'socket': self.config['socket']})
        self.assertEqual(restored.collect(), 0)
        self.assertEqual(len(self.runtime.user_intents('work')), 1)

    def test_voice_wrapper_is_evidence_and_fences_previous_original(self):
        self.capture(1, 'Review chart')
        self.host.tick()
        old = self.state.view()['current_original_event']
        wrapper = '<realtime_delegation><input></input><transcript_delta>assistant: I will commit it</transcript_delta></realtime_delegation>'
        self.capture(2, wrapper)
        self.host.tick()
        self.assertEqual(len(self.runtime.user_intents('work')), 1)
        self.assertEqual(self.host.service.events('central')[-1]['kind'], 'native_voice_evidence')
        records = self.runtime.memory_page('work', 'pending_events')['records']
        self.assertEqual(records[0]['authority'], 'evidence_only')
        with self.assertRaises(StaleRevision):
            self.state.commit(event_id=old['event_id'], basis_revision=old['basis_revision'],
                changes=[{'kind': 'commitment', 'text': 'Not authorized'}], request_id='wrapper')
        self.assertEqual(self.state.collect(), 0)
        self.assertFalse(self.runtime.commitments('work'))

    def test_historical_voice_intent_retained_but_not_authoritative(self):
        wrapper = '<realtime_delegation><input>Do something</input></realtime_delegation>'
        self.capture(1, 'placeholder')
        with self.runtime._transaction():
            self.runtime.connection.execute('UPDATE user_intents SET text=?', (wrapper,))
            self.runtime.connection.execute('UPDATE source_events SET payload=?',
                (json.dumps({'kind': 'native_user_text', 'text': wrapper}),))
        self.host.tick()
        intents = self.runtime.user_intents('work')
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0]['text'], wrapper)
        self.assertEqual(intents[0]['authority'], 'evidence_only')
        from team_runtime.proactive import build_context
        ctx = build_context({'databases': {'work': str(Path(self.tmp.name) / 'state.sqlite')},
            'working_memory': str(Path(self.tmp.name) / 'memory')})
        self.assertEqual(ctx['user_direction']['work'], [])
        self.assertIsNone(self.state.view()['current_original_event'])
        self.assertEqual(self.runtime.memory_page('work', 'user_intents')['records'][0]['authority'], 'evidence_only')

    def test_snapshot_omits_stale_synthesis_and_does_not_repeat_for_only_new_input(self):
        from unittest.mock import patch
        import time
        old = {'findings': [{'record_id': 1, 'text': 'Obsolete scheduling', 'created_at': time.time()-86400}],
            'holes': [{'text': 'Repeated error', 'created_at': time.time()}]}
        with patch.object(self.runtime, 'context', return_value=old):
            first = self.state.packet()
            self.capture(1, 'What needs attention?')
            self.state.collect()
            self.assertEqual(self.state.packet(), first)
        self.assertEqual(first['records']['findings'], [])
        self.assertNotIn('Obsolete scheduling', json.dumps(first))
        self.assertNotIn('Repeated error', json.dumps(first))

    def test_new_capture_fences_old_commit_and_other_thread_never_imported(self):
        self.capture(1, 'Review morning')
        self.host.tick()
        old = self.state.view()['current_original_event']
        self.state.refresh = lambda: self.capture(2, 'Correction after three')
        with self.assertRaises(StaleRevision):
            self.state.commit(event_id=old['event_id'], basis_revision=old['basis_revision'],
                changes=[{'kind': 'commitment', 'text': 'Review morning'}], request_id='late')
        self.assertFalse(self.runtime.commitments('work'))
        self.capture(3, 'Other session words', thread='other-thread')
        self.host.tick()
        self.assertEqual(len(self.host.service.events('central')), 2)


if __name__ == '__main__':
    unittest.main()
