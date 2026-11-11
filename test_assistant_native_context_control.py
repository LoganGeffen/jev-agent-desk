import time
import unittest

import test_voice_transport as transport
from team_runtime.voice_switching import SwitchRefused


class NativeContextControlTests(unittest.TestCase):
    def setUp(self):
        self.fixture = transport.GuardedTransportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.controller = self.fixture.controller
        self.controller._quiet_now = lambda: False
        self.controller.start('a')
        self.fixture.backend.last_speaking = lambda target: time.monotonic() - 60
        self.controller.notice_policy['cooldown_seconds'] = 0
        self.controller.notice_policy['speaking_grace_seconds'] = 1
        state = self.controller.status()
        self.args = {**state['context_fence'], 'generation': state['generation'],
                     'session_id': state['audio']['session_id'],
                     'helper_identity': state['audio']['helper_identity'], 'text': 'Evidence only'}
        self.calls = []
        original = self.fixture.backend.call

        def call(method, arguments, **kwargs):
            if method == 'thread/realtime/appendText':
                self.calls.append((method, arguments))
                return {}
            return original(method, arguments, **kwargs)

        self.fixture.backend.call = call

    def test_context_only_exact_fence_and_dedup(self):
        result = self.controller.publish_context(**self.args)
        self.assertEqual(result['status'], 'context_submitted')
        self.assertEqual(result['heard'], 'unknown')
        self.assertTrue(self.controller.publish_context(**self.args)['replayed'])
        self.assertEqual(self.calls, [('thread/realtime/appendText', {
            'threadId': self.fixture.targets[0].thread_id, 'role': 'developer', 'text': 'Evidence only'})])

    def test_lost_ack_never_retries_context_for_same_session(self):
        def lose_ack(method, arguments):
            self.calls.append((method, arguments))
            raise TimeoutError('ack lost')

        self.fixture.backend.call = lose_ack
        self.assertEqual(self.controller.publish_context(**self.args)['status'], 'uncertain')
        self.assertEqual(self.controller.publish_context(**{**self.args, 'text': 'New evidence'})['status'], 'uncertain')
        self.assertEqual(len(self.calls), 1)

    def test_replacement_during_validation_blocks_append(self):
        original = self.fixture.backend.validate

        def replace(target):
            result = original(target)
            self.fixture.backend.event('thread/realtime/started', target.thread_id,
                                       realtimeSessionId='foreign-session')
            return result

        self.fixture.backend.validate = replace
        with self.assertRaises(SwitchRefused):
            self.controller.publish_context(**self.args)
        self.assertEqual(self.calls, [])

    def test_replacement_during_append_reports_uncertain(self):
        def replace(method, arguments):
            self.calls.append((method, arguments))
            self.fixture.backend.event('thread/realtime/started', arguments['threadId'],
                                       realtimeSessionId='foreign-session')
            return {}

        self.fixture.backend.call = replace
        self.assertEqual(self.controller.publish_context(**self.args)['status'], 'uncertain')
        self.assertEqual(len(self.calls), 1)

    def test_wrong_epoch_helper_thread_and_replaced_session_are_refused(self):
        for field, value in [('subscription_id', 'wrong'), ('start_sequence', -1),
                             ('helper_identity', 'wrong'), ('thread_id', 'wrong')]:
            with self.subTest(field=field), self.assertRaises(SwitchRefused):
                self.controller.publish_context(**{**self.args, field: value})
        self.controller.switch('b')
        self.controller.switch('a')
        with self.assertRaises(SwitchRefused):
            self.controller.publish_context(**self.args)
        self.assertEqual(self.calls, [])

    def test_held_unknown_activity_and_cooldown_never_submit(self):
        self.controller.hold_notices(True)
        self.assertEqual(self.controller.publish_context(**self.args)['status'], 'held')
        self.controller.hold_notices(False)
        self.fixture.backend.last_speaking = lambda target: None
        self.assertEqual(self.controller.publish_context(**self.args)['status'], 'held')
        self.fixture.backend.last_speaking = lambda target: time.monotonic()
        self.assertEqual(self.controller.publish_context(**self.args)['status'], 'held')
        self.fixture.backend.last_speaking = lambda target: time.monotonic() - 60
        self.controller.last_context_notice = time.monotonic()
        self.controller.notice_policy['cooldown_seconds'] = 30
        self.assertEqual(self.controller.publish_context(**self.args)['reason'], 'cooldown')
        self.controller._quiet_now = lambda: True
        self.assertEqual(self.controller.publish_context(**self.args)['reason'], 'user_hold_or_quiet_hours')
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
