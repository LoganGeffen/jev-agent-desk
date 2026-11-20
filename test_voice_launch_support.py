import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import agent_launch
from managed_session import provider_command
from reply_watch import ReadbackPreparation, lead_sentences


class LaunchFlags(unittest.TestCase):
    def test_codex_never_opens_on_the_update_menu(self):
        argv = provider_command('codex', '/tmp/run', 'a' * 32, '/tmp/socket', inherit_settings=True, prompt='Do it.')
        self.assertIn('check_for_update_on_startup=false', argv)
        self.assertEqual(argv[argv.index('check_for_update_on_startup=false') - 1], '-c')
        self.assertEqual(argv[-1], 'Do it.')

    def test_claude_permission_mode_only_when_requested_and_only_for_claude(self):
        plain = provider_command('claude', '/tmp/run', 'a' * 32, '/tmp/socket', inherit_settings=True)
        self.assertNotIn('--permission-mode', plain)
        full = provider_command('claude', '/tmp/run', 'a' * 32, '/tmp/socket', inherit_settings=True,
                                permission_mode='bypassPermissions')
        self.assertEqual(full[full.index('--permission-mode') + 1], 'bypassPermissions')
        for provider, mode in (('codex', 'bypassPermissions'), ('claude', 'plan')):
            with self.assertRaises(ValueError):
                provider_command(provider, '/tmp/run', 'a' * 32, '/tmp/socket', inherit_settings=True, permission_mode=mode)

    def test_launch_settings_carry_permission_mode_and_exact_prompt(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        pane = {'id': '%1', 'identity': 'i', 'provider': 'claude', 'agent': True, 'thread_id': 't', 'workspace': temp.name}
        playground = Mock(socket='/tmp/s.sock', source_session='tabs', log=Path(temp.name) / 'events.jsonl')
        playground.input_lock = threading.Lock()
        playground.validate_pane.return_value = pane
        source = {'tab': '@1', 'pane': '%1', 'identity': 'i'}
        with patch('agent_launch.provider_models', return_value=[{'model': 'opus', 'names': ['opus'], 'efforts': ['high']}]):
            result = agent_launch.resolve_settings(playground, source, {'provider': 'claude', 'model': 'opus', 'effort': 'high',
                                                                        'permission_mode': 'bypassPermissions'})
            self.assertEqual(result['status'], 'ready')
            argv = agent_launch.provider_command(result['settings'], '/tmp/s.sock', '/tmp/run', prompt='-x "quoted" Café')
            self.assertEqual(argv[argv.index('--permission-mode') + 1], 'bypassPermissions')
            self.assertIn('--prompt=-x "quoted" Café', argv)
            for overrides in ({'provider': 'codex', 'model': 'opus', 'effort': 'high', 'permission_mode': 'auto'},
                              {'provider': 'claude', 'model': 'opus', 'effort': 'high', 'permission_mode': 'dontAsk'}):
                with self.assertRaises(ValueError):
                    agent_launch.resolve_settings(playground, source, overrides)


def turn(identifier, text, status='completed'):
    return {'id': identifier, 'status': status, 'items': [{'type': 'agentMessage', 'phase': 'final_answer', 'text': text}]}


class TurnEndLog(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run = Path(temp.name)
        self.agent = {'socket': 'fixture', 'window_id': '@4', 'pane_id': '%4', 'provider': 'codex', 'thread_id': 'th',
                      'process': '1:2', 'label': 'blue-dog', 'run_dir': str(self.run)}
        self.thread = {'turns': [turn('t1', 'Old.')]}
        self.activity = {'state': 'ready', 'turn_id': 't1'}
        self.watch = ReadbackPreparation(Mock(), activity=lambda *_: self.activity)

    def poll(self):
        with patch('reply_watch.history', side_effect=lambda _: self.thread), patch('reply_watch.codex_actions.check_target'):
            self.watch.poll([self.agent])

    def events(self):
        path = self.run / 'turn-ends.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_one_record_per_finished_turn_without_backfill(self):
        self.poll()
        self.assertEqual(self.events(), [], 'first sighting is a baseline')
        self.thread['turns'].append(turn('t2', '', 'inProgress'))
        self.activity = {'state': 'working', 'turn_id': 't2'}
        self.poll()
        self.thread['turns'][-1] = turn('t2', '**Done.** The QC rerun passed for 18 of 19 samples. Details follow below. More.')
        self.activity = {'state': 'unknown', 'turn_id': None}
        self.poll()
        self.activity = {'state': 'ready', 'turn_id': 't2'}
        self.poll()
        self.poll()
        self.activity = {'state': 'unknown', 'turn_id': None}
        self.poll()
        self.activity = {'state': 'ready', 'turn_id': 't2'}
        self.poll()
        events = self.events()
        self.assertEqual(len(events), 1, events)
        self.assertEqual({k: events[0][k] for k in ('tab', 'label', 'provider', 'turn_id', 'state')},
                         {'tab': '@4', 'label': 'blue-dog', 'provider': 'codex', 'turn_id': 't2', 'state': 'ready'})
        self.assertEqual(events[0]['summary'], 'Done. The QC rerun passed for 18 of 19 samples.')
        self.thread['turns'].append(turn('t3', '', 'failed'))
        self.activity = {'state': 'failed', 'turn_id': 't3'}
        self.poll()
        self.assertEqual([e['state'] for e in self.events()], ['ready', 'failed'])

    def test_summary_is_bounded(self):
        self.assertLessEqual(len(lead_sentences('word ' * 500)), 300)
        self.assertEqual(lead_sentences(''), '')


if __name__ == '__main__':
    unittest.main()


class LongClaudeTurn(unittest.TestCase):
    """A turn longer than the 2 MB transcript window must still read as finished, not unknown."""

    def test_turn_starting_before_the_window_is_still_observed_ending(self):
        import claude_actions
        from agent_activity import AgentActivity
        rows = [  # newest first, as thread_read walks the parent chain; no user prompt is inside the window
            {'uuid': 'a3', 'type': 'assistant', 'timestamp': '2026-11-20T19:11:00+00:00',
             'message': {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'All done.'}]}},
            {'uuid': 'u2', 'type': 'user', 'timestamp': '2026-11-20T19:10:00+00:00',
             'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't1', 'content': 'ok'}]}},
            {'uuid': 'a1', 'type': 'assistant', 'timestamp': '2026-11-20T19:09:00+00:00',
             'message': {'stop_reason': 'tool_use', 'content': [{'type': 'tool_use', 'name': 'Bash', 'input': {}}]}},
        ]
        turns = claude_actions.parse_turns(rows)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]['status'], 'completed')
        self.assertTrue(turns[0]['partial'])
        binding = {'session_id': 's', 'event': 'Stop', 'observed_at': '2026-11-20T19:11:01+00:00', 'last_reply': 'All done.'}
        with patch('agent_activity.read_binding', return_value=binding):
            state = AgentActivity.claude({'run_dir': '/x', 'process': '1:2', 'thread_id': 's'}, {'id': 's', 'turns': turns})
        self.assertEqual(state['state'], 'ready', state)
