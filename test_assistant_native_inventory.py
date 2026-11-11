from contextlib import closing
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from team_runtime.assistant_native_inventory import NativeSessionInventory


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.backend = Mock()
        self.backend.call.return_value = {'data': ['home', 'old-ml']}
        target = SimpleNamespace(key='home', thread_id='home', label='Orchestrator',
            tmux_socket='/fixture', codex_home=str(self.root))
        self.inventory = NativeSessionInventory(SimpleNamespace(backend=self.backend),
            {'home': 'home', 'targets': [target]})
        self.panes = 'main\t@3\tML encoding\t%9\t99\tcurrent\tcodex\t/work\nparked\t@9\tML earlier\t%11\t11\told\tcodex\t/work'
        self.tmux = patch('team_runtime.assistant_native_inventory.tmux', return_value=self.panes)
        self.tmux.start(); self.addCleanup(self.tmux.stop)
        self.identity = patch('team_runtime.assistant_native_inventory.process_identity',
            side_effect=lambda pid, **kw: {'process': pid+':123', 'thread_id': 'current-ml' if pid == '99' else 'old-ml'})
        self.identity.start(); self.addCleanup(self.identity.stop)

    def test_current_standalone_and_parked_shared_remain_distinct(self):
        rows = self.inventory.sessions()
        self.assertEqual(rows[0]['thread_id'], 'current-ml')
        self.assertEqual(rows[0]['access'], 'standalone_live')
        self.assertFalse(rows[0]['parked'])
        self.assertTrue(rows[1]['parked'])
        self.assertEqual(rows[1]['access'], 'shared_live')
        self.assertEqual(self.backend.call.call_args.args[0], 'thread/loaded/list')

    def test_read_actual_standalone_original_without_resume_or_input(self):
        path = self.root/'rollout.jsonl'
        path.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'current-ml', 'cwd': '/work'}})+'\n'+
            json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                'content': [{'type': 'output_text', 'text': 'Real calls exist; choose the encoding.'}]}})+'\n')
        with closing(sqlite3.connect(self.root/'state_5.sqlite')) as db:
            db.execute('CREATE TABLE threads (id TEXT,rollout_path TEXT)')
            db.execute('INSERT INTO threads VALUES (?,?)', ('current-ml', str(path)))
            db.commit()
        with path.open('a') as stream:
            stream.write(json.dumps({'type': 'realtime_item', 'timestamp': '2026-11-11T13:46:41Z',
                'payload': {'type': 'transcript_segment', 'role': 'assistant',
                    'realtime_session_id': 'voice-1', 'text': 'Choose how to encode the calls.'}})+'\n')
        result = self.inventory.read('current-ml')
        self.assertEqual(result['messages'][0]['text'], 'Real calls exist; choose the encoding.')
        self.assertEqual(result['spoken_messages'][0]['text'], 'Choose how to encode the calls.')
        self.assertEqual(result['spoken_messages'][0]['realtime_session_id'], 'voice-1')
        self.assertNotEqual(result['messages'][0]['text'], result['spoken_messages'][0]['text'])
        self.assertFalse(result['resumed'])
        self.assertTrue(all(c.args[0] == 'thread/loaded/list' for c in self.backend.call.call_args_list))


if __name__ == '__main__':
    unittest.main()
