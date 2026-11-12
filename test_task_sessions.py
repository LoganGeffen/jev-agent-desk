import json
import os
from pathlib import Path
import subprocess
import shlex
import sys
import threading
import uuid
from unittest.mock import patch

from codex_actions import tmux
from server import make_server
from task_session_cli import request
from test_jarvis_tools import DisposableDesk


class TaskSessionTests(DisposableDesk):
    def setUp(self):
        super().setUp()
        def identity(pid, **kwargs):
            stamp = str(pid)+':'+Path('/proc', str(pid), 'stat').read_text().split()[21]
            return {'process': stamp, 'thread_id': str(uuid.uuid5(uuid.NAMESPACE_OID, stamp)), 'tracking': 'synthetic'}
        for target in ('server.process_identity', 'codex_actions.process_identity'):
            p = patch(target, side_effect=identity); p.start(); self.addCleanup(p.stop)
        source_tab = self.app.observe()['tabs'][0]
        source = source_tab['panes'][0]
        self.source = {'tab': source_tab['id'], 'pane': source['id'], 'identity': source['identity']}
        self.spec = {'source': self.source, 'issuer_thread': source['thread_id'], 'delegate_thread': str(uuid.uuid4()),
            'task': {'name': 'Disposable task', 'provider': 'codex', 'model': 'synthetic', 'effort': 'high',
                     'cwd': str(self.root), 'prompt': 'Preserve literal task\nwith $shell and `quotes`.'},
            'user_authorization': {'source_ref': 'fixture:user:1', 'text': 'Launch and clean up this disposable task'},
            'allow_cleanup': True}
        catalog = patch('agent_launch.provider_models', return_value=[{'model': 'synthetic', 'names': ['synthetic'], 'efforts': ['high']}])
        catalog.start(); self.addCleanup(catalog.stop)
        def command(settings, socket, run_dir, prompt=None):
            self.assertEqual(prompt, self.spec['task']['prompt'])
            return ['/bin/bash', '-c', 'exec -a codex '+shlex.join([sys.executable, str(self.root/'fixture.py'), str(self.root/'child.input')])]
        provider = patch('agent_launch.provider_command', side_effect=command)
        provider.start(); self.addCleanup(provider.stop)
        self.server = make_server(self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start(); self.addCleanup(self.stop_http)
        self.url = 'http://127.0.0.1:'+str(self.server.server_port)
        self.grant_path = self.root/'grant.json'
        self.spec_path = self.root/'spec.json'; self.spec_path.write_text(json.dumps(self.spec))

    def stop_http(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(2)

    def cli(self, action, *args):
        result = subprocess.run([sys.executable, str(Path(__file__).with_name('task_session_cli.py')), '--grant', str(self.grant_path), action, *args], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def issue(self):
        result = self.cli('issue', '--url', self.url, '--spec', str(self.spec_path))
        self.assertNotIn('token', result)
        self.assertEqual(self.grant_path.stat().st_mode & 0o777, 0o600)
        return json.loads(self.grant_path.read_text())['token']

    def test_cli_http_launch_read_cleanup_owned_child_without_focus(self):
        for key, value in [('id', 'historical-pair'), ('role', 'producer'), ('peer', '%999')]:
            tmux(self.socket, 'set-option', '-p', '-t', self.source['pane'], '@agent_handoff_'+key, value)
        metadata = tmux(self.socket, 'display-message', '-p', '-t', self.source['pane'], '#{@agent_handoff_id}:#{@agent_handoff_role}:#{@agent_handoff_peer}')
        before = tmux(self.socket, 'display-message', '-p', '#{window_id}:#{pane_id}')
        self.issue()
        launched = self.cli('launch')
        self.assertTrue(launched['ok'], launched)
        self.assertEqual(self.cli('launch'), launched)
        self.assertEqual(tmux(self.socket, 'display-message', '-p', '#{window_id}:#{pane_id}'), before)
        self.assertEqual(len(self.app.observe()['tabs']), 4)
        self.assertEqual(tmux(self.socket, 'display-message', '-p', '-t', self.source['pane'], '#{@agent_handoff_id}:#{@agent_handoff_role}:#{@agent_handoff_peer}'), metadata)
        history = {'turns': [{'id': 'task-turn', 'status': 'completed', 'items': [
            {'type': 'userMessage', 'id': 'fixture-user', 'clientId': None, 'startedAtMs': 1, 'completedAtMs': 1,
             'content': [{'type': 'text', 'text': self.spec['task']['prompt'], 'text_elements': []}]},
            {'type': 'agentMessage', 'text': 'Disposable result'}]}]}
        with patch('server.conversation_page', return_value=history), patch('native_edit.require_empty_composer'):
            self.assertEqual(self.cli('read')['turns'][0]['id'], 'task-turn')
            self.assertEqual(self.cli('cleanup')['status'], 'cleaned')
            self.assertEqual(self.cli('cleanup')['status'], 'cleaned')
        self.assertEqual(len(self.app.observe()['tabs']), 3)
        self.app.validate_pane(self.source['tab'], self.source['pane'], self.source['identity'])

    def test_grant_rejects_widening_and_source_identity_change(self):
        token = self.issue()
        with self.assertRaises(Exception):
            request(self.url, '/api/task-sessions/action', {'token': token, 'action': 'launch', 'prompt': 'other'})
        with patch.object(self.app, 'validate_pane', side_effect=ValueError('source changed')):
            result = self.cli('launch')
        self.assertFalse(result['ok'])
        self.assertEqual(len(self.app.observe()['tabs']), 3)
        self.assertEqual(self.cli('launch'), result)

    def test_cleanup_refuses_active_unknown_draft_new_input_and_foreign_identity(self):
        self.issue(); result = self.cli('launch'); self.assertTrue(result['ok'])
        token = json.loads(self.grant_path.read_text())['token']
        history = {'turns': [{'id': 'task-turn', 'status': 'completed', 'items': [{'type': 'userMessage', 'content': [{'type': 'text', 'text': self.spec['task']['prompt'], 'text_elements': []}]}]}]}
        with patch('server.conversation_page', return_value=history), patch('native_edit.require_empty_composer') as composer:
            for state in ('working', 'unknown'):
                with patch.object(self.app.activity, 'read', return_value={'state': state}):
                    with self.assertRaises(ValueError):self.app.task_sessions.action(token, 'cleanup')
            history['turns'][0]['items'].append({'type': 'userMessage', 'content': [{'type': 'text', 'text': 'New human task'}]})
            with self.assertRaises(ValueError):self.app.task_sessions.action(token, 'cleanup')
            history['turns'][0]['items'].pop()
            composer.side_effect = ValueError('draft present')
            with self.assertRaises(ValueError):self.app.task_sessions.action(token, 'cleanup')
        actual = self.app.validate_pane(result['tab'], result['pane'], result['identity'])
        with patch.object(self.app, 'validate_pane', return_value={**actual, 'thread_id': str(uuid.uuid4())}):
            with self.assertRaises(ValueError):self.app.task_sessions.action(token, 'read')
        with patch.object(self.app, 'validate_pane', side_effect=ValueError('replaced')):
            with self.assertRaises(ValueError):self.app.task_sessions.action(token, 'read')
        self.assertEqual(len(self.app.observe()['tabs']), 4)

    def test_uncertain_launch_revoke_and_old_owned_grant(self):
        token = self.issue()
        with patch.object(self.app.workspace_actions, 'run', side_effect=TimeoutError('lost response')) as launch:
            with self.assertRaises(TimeoutError):self.app.task_sessions.action(token, 'launch')
            self.assertEqual(self.app.task_sessions.action(token, 'launch')['status'], 'uncertain')
            self.assertEqual(launch.call_count, 1)
        with patch('task_sessions.time.time', return_value=10**12):
            self.assertEqual(self.app.task_sessions.action(token, 'status')['result']['status'], 'uncertain')
        self.assertEqual(self.cli('revoke')['status'], 'revoked')
        with self.assertRaises(ValueError):self.app.task_sessions.action(token, 'status')
