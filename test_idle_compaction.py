import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from team_runtime.idle_compaction import Held, tick


class IdleCompactionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.state = self.home / 'state'
        self.state.mkdir()
        self.command = self.home / 'command'
        self.thread = 'disposable'
        self.command.write_text(json.dumps(dict(thread_id=self.thread, project=str(self.home), daemon_socket='fake')))
        self.path = self.home / '.codex/sessions/rollout.jsonl'
        self.path.parent.mkdir(parents=True)
        self.events = []
        self.row('session_meta', dict(id=self.thread, cwd=str(self.home)))
        self.turn = 'one'
        self.finish_turn(self.turn)
        self.calls = []
        self.active = False

    def row(self, kind, payload):
        self.events.append(dict(type=kind, payload=payload, timestamp=datetime.fromtimestamp(990, timezone.utc).isoformat()))
        self.path.write_text(''.join(json.dumps(e)+'\n' for e in self.events))

    def finish_turn(self, turn):
        self.row('event_msg', dict(type='task_started', turn_id=turn))
        self.row('event_msg', dict(type='item_completed', thread_id=self.thread, turn_id=turn, item=dict(type='UserMessage')))
        self.row('event_msg', dict(type='token_count', info=dict(last_token_usage=dict(total_tokens=120001))))
        self.row('event_msg', dict(type='task_complete', turn_id=turn))

    def enable(self):
        (self.state/'phone-verification.json').write_text(json.dumps(dict(thread_id=self.thread, app_voice_hook_verified=True,
                                                                         app_voice_after_compaction_verified=True)))

    def call(self, method, params):
        self.assertEqual(params['threadId'], self.thread)
        self.calls.append(method)
        if method == 'thread/read':
            return {'thread': dict(id=self.thread, sessionId=self.thread, cwd=str(self.home), path=str(self.path),
                                   status={'type':'active' if self.active else 'idle'})}
        if method == 'thread/turns/list':
            return {'data':[dict(id=self.turn, status='completed')]}
        if method == 'thread/queue/list':
            return {'data':[]}
        self.assertEqual(method, 'thread/compact/start')
        return {}

    def close(self):
        pass

    def tick(self, now=1000):
        return tick(self.command, self.state, self.thread, True, lambda _: self, lambda: now)

    def test_submit_once_only_and_apply_cooldown(self):
        self.enable()
        self.assertEqual(self.tick()['status'], 'submitted')
        with self.assertRaisesRegex(Held, 'duplicate'):
            self.tick()
        self.turn = 'two'
        self.finish_turn(self.turn)
        with self.assertRaisesRegex(Held, 'cooldown'):
            self.tick()
        self.assertEqual(self.calls.count('thread/compact/start'), 1)

    def test_phone_gate_busy_or_stale_hold(self):
        self.assertEqual(self.tick()['reason'], 'phone verification pending')
        self.enable()
        self.active = True
        self.assertEqual(self.tick()['reason'], 'thread active')
        self.active = False
        self.assertIn('window', self.tick(now=1500)['reason'])
        self.assertNotIn('thread/compact/start', self.calls)

    def test_wrong_owner_and_latest_turn_rejected(self):
        self.enable()
        self.turn = 'unknown'
        self.assertIn('unverified', self.tick()['reason'])
        self.command.write_text(json.dumps(dict(thread_id='another')))
        with self.assertRaisesRegex(Held, 'owner changed'):
            self.tick()
        self.assertNotIn('thread/compact/start', self.calls)

    def test_acknowledgement_loss_stays_held(self):
        self.enable()
        original = self.call
        def failing(method, params):
            if method == 'thread/compact/start':
                raise TimeoutError()
            return original(method, params)
        with patch.object(self, 'call', side_effect=failing), self.assertRaises(TimeoutError):
            self.tick()
        with self.assertRaisesRegex(Held, 'unsettled'):
            self.tick()
