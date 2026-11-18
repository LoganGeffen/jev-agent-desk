import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from team_runtime.cli import load_service_config
from team_runtime.models import RoleContext
from team_runtime.native_provider import ClaudeProvider, CodexProvider, FailoverProvider, provider_from_config
from team_runtime.proactive import NudgeProvider
from team_runtime.assistant_provider import NativeConversationProvider


def fake_claude(envelope, record):
    class Process:
        pid = 987654321
        returncode = 0
        def __init__(self, command, **kwargs):
            record.update(command=command, env=kwargs['env'], cwd=kwargs['cwd'])
            self.stdout = kwargs['stdout']
        def communicate(self, payload, timeout):
            record['prompt'] = payload.decode()
            self.stdout.write(json.dumps(envelope).encode())
        def wait(self): pass
    return Process


class ClaudeProviderTests(unittest.TestCase):
    def context(self, task_id='claude-task'):
        return RoleContext(task_id, 'work', 'awareness', 0, (), (), (), (), (), ())

    def test_structured_output_decodes_through_shared_validator(self):
        record = {}
        envelope = {'type': 'result', 'subtype': 'success', 'is_error': False,
                    'structured_output': {'summary': 'ok', 'findings': [], 'holes': [], 'followups': [], 'followup_reviewed_refs': [], 'followup_classifications': []},
                    'modelUsage': {'claude-sonnet-fixture': {}}}
        with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-do-not-pass', 'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 'parent'}), \
             patch('team_runtime.native_provider.subprocess.Popen', fake_claude(envelope, record)):
            provider = ClaudeProvider(model='sonnet')
            result = provider.run('awareness', self.context())
        self.assertEqual(result.summary, 'ok')
        self.assertEqual(provider.last_run_metadata['resolved_model'], 'claude-sonnet-fixture')
        command = record['command']
        self.assertNotIn('--bare', command)
        self.assertEqual(command[command.index('--tools')+1], '')
        self.assertEqual(command[command.index('--setting-sources')+1], '')
        self.assertIn('--no-session-persistence', command)
        self.assertIn('--strict-mcp-config', command)
        self.assertEqual(json.loads(command[command.index('--settings')+1]), {'disableAllHooks': True})
        schema = json.loads(command[command.index('--json-schema')+1])
        self.assertIn('followup_classifications', schema['properties'])
        self.assertNotIn('ANTHROPIC_API_KEY', record['env'])
        self.assertNotIn('CLAUDECODE', record['env'])
        self.assertFalse(any(key.startswith('CLAUDE_CODE_') for key in record['env']))
        self.assertIn('CONTEXT_JSON:', record['prompt'])

    def test_error_envelope_fails_and_is_captured_privately(self):
        record = {}
        envelope = {'type': 'result', 'subtype': 'error_max_turns', 'is_error': True, 'result': 'Bearer secret-token-value'}
        with tempfile.TemporaryDirectory() as folder, \
             patch('team_runtime.native_provider.subprocess.Popen', fake_claude(envelope, record)):
            with self.assertRaisesRegex(RuntimeError, 'error_max_turns'):
                ClaudeProvider(working_memory=folder).run('awareness', self.context('claude-failed'))
            saved = (Path(folder)/'analyst-failures/claude-failed.json').read_text()
            self.assertEqual(json.loads(saved)['error_type'], 'RuntimeError')
            self.assertNotIn('secret-token-value', saved)

    def test_missing_structured_output_is_rejected(self):
        envelope = {'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'prose only'}
        with patch('team_runtime.native_provider.subprocess.Popen', fake_claude(envelope, {})):
            with self.assertRaisesRegex(ValueError, 'structured output'):
                ClaudeProvider().run('awareness', self.context())

    def test_invalid_structured_output_uses_same_rejection_as_codex(self):
        envelope = {'type': 'result', 'subtype': 'success', 'is_error': False, 'structured_output': {'summary': 'wrong shape'}}
        with patch('team_runtime.native_provider.subprocess.Popen', fake_claude(envelope, {})):
            with self.assertRaisesRegex(ValueError, 'invalid role result'):
                ClaudeProvider().run('awareness', self.context())

    def test_timeout_kills_process_group(self):
        class Process:
            pid = 123456780
            def __init__(self, command, **kwargs): pass
            def communicate(self, payload, timeout):
                raise subprocess.TimeoutExpired('claude', timeout)
            def wait(self): pass
        with patch('team_runtime.native_provider.subprocess.Popen', Process), patch('team_runtime.native_provider.os.killpg') as kill:
            with self.assertRaises(subprocess.TimeoutExpired):
                ClaudeProvider().run('awareness', self.context())
            kill.assert_called_once_with(Process.pid, signal.SIGKILL)

    def test_config_selects_engine_and_defaults_to_codex(self):
        self.assertIs(type(provider_from_config(None, 60)), CodexProvider)
        provider = provider_from_config({'engine': 'claude', 'model': 'haiku'}, 60, '/tmp/memory')
        self.assertIs(type(provider), ClaudeProvider)
        self.assertEqual((provider.model, provider.effort, provider.timeout), ('haiku', 'low', 60))

    def test_effort_can_differ_by_role(self):
        record = {}
        envelope = {'type': 'result', 'subtype': 'success', 'is_error': False,
                    'structured_output': {'summary': 'ok', 'findings': [], 'holes': [], 'followups': [], 'followup_reviewed_refs': [], 'followup_classifications': []}}
        provider = ClaudeProvider(effort={'awareness': 'medium', 'task_coordination': 'low'})
        with patch('team_runtime.native_provider.subprocess.Popen', fake_claude(envelope, record)):
            provider.run('awareness', self.context())
            self.assertEqual(record['command'][record['command'].index('--effort')+1], 'medium')
            provider.run('task_coordination', RoleContext('t2', 'work', 'task_coordination', 0, (), (), (), (), (), ()))
            self.assertEqual(record['command'][record['command'].index('--effort')+1], 'low')

    def test_failover_only_on_quota_errors(self):
        class Engine:
            def __init__(self, error=None): self.error, self.calls = error, 0
            def run(self, role, context):
                self.calls += 1
                if self.error: raise self.error
                return 'ok'
            def publish(self, *args): pass
        primary, fallback = Engine(RuntimeError("native role failed with exit 1: ERROR: You've hit your usage limit")), Engine()
        self.assertEqual(FailoverProvider(primary, fallback).run('awareness', None), 'ok')
        self.assertEqual(fallback.calls, 1)
        primary, fallback = Engine(RuntimeError('native role failed with exit 1: invalid schema')), Engine()
        with self.assertRaises(RuntimeError):
            FailoverProvider(primary, fallback).run('awareness', None)
        self.assertEqual(fallback.calls, 0)
        provider = provider_from_config({'engine': 'claude', 'model': 'sonnet', 'fallback': {'engine': 'codex'}}, 60)
        self.assertIs(type(provider.primary), ClaudeProvider)
        self.assertIs(type(provider.fallback), CodexProvider)

    def test_service_config_validates_analyst(self):
        base = {'db': 'team.sqlite3', 'socket': 'monitor.sock', 'scope': 'work', 'poll_seconds': 1,
                'role_seconds': 1, 'provider_timeout': 60, 'sources': [{'kind': 'synthetic'}]}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'config.json'
            path.write_text(json.dumps({**base, 'analyst': {'engine': 'claude', 'model': 'sonnet'}}))
            self.assertEqual(load_service_config(path)['analyst']['engine'], 'claude')
            path.write_text(json.dumps({**base, 'analyst': {'engine': 'claude', 'fallback': {'engine': 'codex', 'model': 'gpt-6.2-sol'}}}))
            self.assertEqual(load_service_config(path)['analyst']['fallback']['engine'], 'codex')
            path.write_text(json.dumps({**base, 'analyst': {'engine': 'claude', 'effort': {'awareness': 'medium'}}}))
            self.assertEqual(load_service_config(path)['analyst']['effort'], {'awareness': 'medium'})
            for invalid in ({'engine': 'gpt'}, {'engine': 'claude', 'extra': 'x'}, 'claude', {'model': ''},
                            {'engine': 'claude', 'fallback': {'engine': 'codex', 'fallback': {}}}, {'fallback': 'codex'},
                            {'engine': 'claude', 'effort': {'bogus': 'low'}}, {'engine': 'claude', 'effort': {}}):
                path.write_text(json.dumps({**base, 'analyst': invalid}))
                with self.assertRaises(ValueError):
                    load_service_config(path)

    def test_proactive_and_assistant_claude_engines_share_isolated_call(self):
        record = {}
        envelope = {'type': 'result', 'subtype': 'success', 'is_error': False, 'structured_output': {'candidates': []},
                    'modelUsage': {'claude-sonnet-fixture': {}}}
        with patch('team_runtime.native_provider.subprocess.Popen', fake_claude(envelope, record)), \
             patch('team_runtime.proactive.candidate_schema', return_value={'type': 'object'}):
            self.assertEqual(NudgeProvider(30, None, 'claude').run({'fresh': []}), {'candidates': []})
        self.assertEqual(record['command'][record['command'].index('--model')+1], 'sonnet')
        self.assertIn('proactive relevance analyst', record['command'][record['command'].index('--system-prompt')+1])
        with self.assertRaises(ValueError):
            NudgeProvider(30, None, 'gpt')
        provider = NativeConversationProvider(executable='claude', model='opus', effort='medium')
        envelope['structured_output'] = {'reply': 'ok'}
        with patch('team_runtime.native_provider.subprocess.Popen', fake_claude(envelope, record)):
            self.assertEqual(provider._execute('prompt', {'type': 'object'}), {'reply': 'ok'})
        self.assertEqual(provider._local.last_run['observed_model'], 'claude-sonnet-fixture')
        self.assertEqual(record['command'][record['command'].index('--effort')+1], 'medium')
        envelope.update(is_error=True, subtype='error_during_execution')
        with patch('team_runtime.native_provider.subprocess.Popen', fake_claude(envelope, record)):
            with self.assertRaisesRegex(RuntimeError, 'no change accepted'):
                provider._execute('prompt', {'type': 'object'})


if __name__ == '__main__':
    unittest.main()
