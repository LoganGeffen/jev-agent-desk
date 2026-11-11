import copy
import unittest

import test_assistant_native_support as support_tests
from team_runtime.assistant import AssistantService
from team_runtime.assistant_native_state import NativeConversationState
from team_runtime.models import UserPrincipal


class NativeRealtimeStateTests(unittest.TestCase):
    def setUp(self):
        self.fixture = support_tests.NativeContextSupportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        principal = UserPrincipal('fixture-user', True, frozenset({'fixture'}))
        self.service = AssistantService(self.fixture.runtime, None, self.fixture.gateway)
        self.state = NativeConversationState(self.service, principal, {
            'scope': 'fixture', 'conversation_id': 'central', 'thread_id': self.fixture.binding['target']['thread_id'],
            'source_id': 'native-fixture', 'socket': '/unused'})
        self.state.realtime_binding = self.fixture.binding
        self.observed = []
        self.host = self.fixture.transcript_host(self.observed)
        self.fixture.fixture.controller.start('a')

    def transcript(self, role, text):
        self.fixture.backend.event('thread/realtime/transcript/done', self.state.config['thread_id'],
                                   role=role, text=text)
        self.host.observer.poll()
        return self.observed[-1]

    def test_original_user_and_assistant_have_distinct_durable_authority_without_dispatch(self):
        event = self.transcript('user', '  Keep samples 17–24 excluded.  ')
        first = self.state.capture_realtime(event)
        self.assertTrue(self.state.capture_realtime(event)['replayed'])
        self.state.capture_realtime(self.transcript('assistant', 'The rerun is pending.'))
        rows = self.service.events('central')
        self.assertEqual([row['kind'] for row in rows], ['user_text', 'voice_utterance'])
        self.assertEqual(rows[0]['text'], event['text'])
        self.assertEqual(rows[0]['payload']['native_thread_id'], self.state.config['thread_id'])
        self.assertIsNone(rows[1]['principal_id'])
        self.assertIsNone(rows[1]['reply_to'])
        self.assertEqual(len(self.fixture.runtime.user_intents('fixture')), 1)
        self.assertFalse(first['dispatched'])
        self.assertEqual(self.fixture.calls, [])
        self.assertEqual(self.state.collect(), 0)

    def test_wrong_thread_role_binding_and_changed_same_reference_refused(self):
        event = self.transcript('user', 'Exact original')
        self.state.capture_realtime(event)
        for key, value in [('thread_id', 'wrong'), ('role', 'unknown'), ('binding', {}), ('text', 'Changed')]:
            altered = copy.deepcopy(event)
            altered[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.state.capture_realtime(altered)
        self.assertEqual(len(self.fixture.runtime.user_intents('fixture')), 1)
        self.assertEqual(len(self.service.events('central')), 1)


if __name__ == '__main__':
    unittest.main()
