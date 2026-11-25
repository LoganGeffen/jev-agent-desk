import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from team_runtime.mcp import handle, request
from team_runtime.native_provider import CodexProvider, decode_result
from team_runtime.models import RoleContext


class NativeProviderTests(unittest.TestCase):
    def test_unknown_provenance_and_malformed_results_rejected(self):
        value = {'summary': 'observed', 'findings': [{'text': 'finding', 'evidence_refs': ['invented']}], 'holes': []}
        with self.assertRaises(ValueError):
            decode_result(value, {'real'})
        value['findings'][0]['evidence_refs'] = ['real']
        self.assertEqual(decode_result(value, {'real'}).findings[0].evidence_refs, ('real',))
        value['authority'] = True
        with self.assertRaises(ValueError):
            decode_result(value, {'real'})

    def test_native_command_has_no_tools_and_uses_ephemeral_isolated_directory(self):
        context = RoleContext('task', 'scope', 'awareness', 0, (), (), (), (),
                              tuple({'text': str(i), 'evidence_refs': []} for i in range(51)), ())
        class Process:
            returncode = 0
            def __init__(self, command, **kwargs):
                self.command = command
                self.cwd = kwargs['cwd']
                self.output = Path(command[command.index('--output-last-message') + 1])
                assert '--ignore-user-config' in command and '--ephemeral' in command
                assert command[command.index('--sandbox') + 1] == 'read-only'
                assert 'features.use_legacy_landlock=true' in command
                assert Path(kwargs['env']['PATH']).is_dir()
                assert list(Path(kwargs['env']['PATH']).iterdir()) == []
                assert 'features.shell_tool=false' in command
                assert 'features.unified_exec=false' in command
                assert 'web_search="disabled"' in command
                assert 'OPENAI_API_KEY' not in kwargs['env']
            def communicate(self, payload, timeout):
                data = json.loads(payload.split(b'CONTEXT_JSON:\n', 1)[1])
                assert data['history_window']['findings']['older_omitted'] == 1
                assert len(data['findings']) == 50
                self.output.write_text(json.dumps({'summary': 'No new evidence', 'findings': [], 'holes': []}))
        with patch('team_runtime.native_provider.subprocess.Popen', Process), patch('team_runtime.native_provider.platform.release', return_value='microsoft-standard-WSL2'):
            result = CodexProvider().run('awareness', context)
        self.assertEqual(result.summary, 'No new evidence')


class MCPTests(unittest.TestCase):
    def test_stdio_catalog_is_read_only_and_unknown_mutations_rejected(self):
        response = handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}, '/none', 'p')
        self.assertEqual([tool['name'] for tool in response['result']['tools']],
                         ['team_context', 'team_status', 'team_recall', 'team_record',
                          'brain_search', 'brain_sessions', 'loops_list'])
        self.assertTrue(all(tool['annotations']['readOnlyHint'] for tool in response['result']['tools']))
        with self.assertRaises(ValueError):
            handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'team_intent'}}, '/none', 'p')
        with self.assertRaises(ValueError):
            handle({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'team_context', 'arguments': {'scope': 'other'}}}, '/none', 'p')

    def test_disconnected_monitor_reports_error_not_empty_success(self):
        response = handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'team_status'}}, '/missing', 'p')
        self.assertTrue(response['result']['isError'])

    def test_socket_read_uses_host_configured_scope(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'monitor.sock'
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(path))
                server.listen()
                seen = []
                def serve():
                    connection, _ = server.accept()
                    with connection, connection.makefile('rb') as reader:
                        seen.append(json.loads(reader.readline()))
                        connection.sendall(b'{"result":{"scope":"project","ok":true}}\n')
                worker = threading.Thread(target=serve)
                worker.start()
                result = request(path, 'project', 'team_context')
                worker.join(3)
                self.assertTrue(result['ok'])
                self.assertEqual(seen, [{'tool': 'team_context', 'scope': 'project'}])


if __name__ == '__main__':
    unittest.main()
