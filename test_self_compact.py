import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from team_runtime import self_compact

SESSION = '11111111-2222-3333-4444-555555555555'
RULE = '─' * 40


def screen(text, busy=False):
    footer = '  esc to interrupt' if busy else '  ? for shortcuts'
    return '\n'.join(['output', RULE, '❯ ' + text, RULE, footer])


class Pane:
    def __init__(self, screens):
        self.screens, self.calls = list(screens), []

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == 'capture-pane':
            return self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
        if args[0] == 'send-keys' and args[3] == '-l':
            self.screens = [screen(args[4])]
        return ''


class SelfCompactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        (root / 'command.json').write_text(json.dumps({'thread_id': 'desk:claude:' + SESSION}))
        self.path = root / 'request.json'
        self.profile = {'command_context': {'config': str(root / 'command.json')}, 'self_compact': {'request': str(self.path)}}
        self.stop = {'hook_event_name': 'Stop', 'session_id': SESSION}
        self.environ = {'TMUX_PANE': '%7', 'TMUX': '/tmp/sock,1,2'}

    def tearDown(self):
        self.temp.cleanup()

    def status(self):
        return json.loads(self.path.read_text())['status']

    def test_request_is_single_and_bounded(self):
        self_compact.request(self.profile, 'keep  the\nmigration ledger')
        self.assertEqual(json.loads(self.path.read_text())['instructions'], 'keep the migration ledger')
        with self.assertRaises(ValueError):
            self_compact.request(self.profile, 'second')
        with self.assertRaises(ValueError):
            self_compact.request(self.profile | {'self_compact': {'request': str(self.path) + '2'}}, 'x' * 401)

    def test_stop_claims_once_for_the_central_session_in_its_pane(self):
        self_compact.request(self.profile, 'keep ledger')
        spawn = mock.Mock()
        with mock.patch.object(self_compact, 'pane_hosts_hook', return_value=True):
            self.assertIsNone(self_compact.on_stop(self.profile, dict(self.stop, session_id='other'), self.environ, spawn=spawn))
            self.assertIsNotNone(self_compact.on_stop(self.profile, self.stop, self.environ, spawn=spawn))
            self.assertIsNone(self_compact.on_stop(self.profile, self.stop, self.environ, spawn=spawn))
        self.assertEqual(spawn.call_count, 1)
        self.assertEqual(spawn.call_args[0][0][-2:], ['%7', '/tmp/sock'])
        self.assertEqual(self.status(), 'firing')

    def test_stale_or_foreign_pane_requests_never_fire(self):
        self_compact.request(self.profile, 'keep ledger', now=time.time() - 1000)
        spawn = mock.Mock()
        self.assertIsNone(self_compact.on_stop(self.profile, self.stop, self.environ, spawn=spawn))
        self.assertEqual(self.status(), 'expired')
        self.path.unlink()
        self_compact.request(self.profile, 'keep ledger')
        with mock.patch.object(self_compact, 'pane_hosts_hook', return_value=False):
            self.assertIsNone(self_compact.on_stop(self.profile, self.stop, self.environ, spawn=spawn))
        self.assertEqual(self.status(), 'failed')
        spawn.assert_not_called()

    def test_typist_waits_for_idle_empty_prompt_then_submits(self):
        self_compact.request(self.profile, 'keep ledger')
        pane = Pane([screen('', busy=True), screen('half typed'), screen('')])
        self.assertEqual(self_compact.fire(self.path, '%7', 's', tmux=pane, sleep=lambda _: None), 'sent')
        keys = [call for call in pane.calls if call[0] == 'send-keys']
        self.assertEqual(keys, [('send-keys', '-t', '%7', '-l', '/compact keep ledger'), ('send-keys', '-t', '%7', 'Enter')])
        self.assertEqual(self.status(), 'sent')

    def test_typist_never_presses_enter_on_mixed_input(self):
        self_compact.request(self.profile, 'keep ledger')
        pane = Pane([screen('')])
        original = pane.__call__

        def mixed(*args):
            result = original(*args)
            if args[0] == 'send-keys':
                pane.screens = [screen('Logan text/compact keep ledger')]
            return result
        self.assertEqual(self_compact.fire(self.path, '%7', 's', tmux=mixed, sleep=lambda _: None), 'uncertain')
        self.assertNotIn(('send-keys', '-t', '%7', 'Enter'), pane.calls)

    def test_typist_skips_when_never_idle(self):
        self_compact.request(self.profile, 'keep ledger')
        pane = Pane([screen('draft')])
        self.assertEqual(self_compact.fire(self.path, '%7', 's', tmux=pane, sleep=lambda _: None, wait_seconds=0.01), 'skipped')
        self.assertFalse([call for call in pane.calls if call[0] == 'send-keys'])


if __name__ == '__main__':
    unittest.main()
