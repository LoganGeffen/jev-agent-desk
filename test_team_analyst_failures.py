from dataclasses import asdict
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from team_runtime.models import RoleContext
from team_runtime.native_provider import CodexProvider, result_schema, slim_awareness
from team_runtime.followups import evidence_units


class AnalystFailureTests(unittest.TestCase):
    def test_decode_failure_retains_private_bounded_output_and_exact_reason(self):
        with tempfile.TemporaryDirectory() as folder:
            context = RoleContext('task-failed', 'work', 'awareness', 0, (), (), (), (), (), ())
            class Process:
                returncode = 0
                def __init__(self, command, **kwargs):
                    self.output = Path(command[command.index('--output-last-message')+1])
                    kwargs['stderr'].write(b'model: actual-fixture-model\nBearer do-not-retain-this\n')
                def communicate(self, payload, timeout):
                    self.output.write_text('{"summary":"wrong shape","url":"https://fixture.invalid/?secret=value"}')
            with patch('team_runtime.native_provider.subprocess.Popen', Process):
                with self.assertRaisesRegex(ValueError, 'invalid role result'):
                    CodexProvider(model='requested-fixture', working_memory=folder).run('awareness', context)
            path = Path(folder)/'analyst-failures/task-failed.json'
            saved = json.loads(path.read_text())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(saved['error'], 'invalid role result')
            self.assertEqual(saved['resolved_model'], 'actual-fixture-model')
            self.assertIn('wrong shape', saved['output'])
            self.assertNotIn('secret=value', path.read_text())
            self.assertNotIn('do-not-retain-this', path.read_text())
            self.assertIsNotNone(saved['schema'])
            self.assertLess(path.stat().st_size, 512*1024)

    def test_timeout_captures_partial_output_without_acknowledging_units(self):
        with tempfile.TemporaryDirectory() as folder:
            context = RoleContext('timeout', 'work', 'awareness', 0, (), (), (), (), (), ())
            class Process:
                pid = 123456789
                def __init__(self, command, **kwargs):
                    self.output = Path(command[command.index('--output-last-message')+1])
                def communicate(self, payload, timeout):
                    self.output.write_text('{partial')
                    raise subprocess.TimeoutExpired('native', timeout)
                def wait(self): pass
            with patch('team_runtime.native_provider.subprocess.Popen', Process), patch('team_runtime.native_provider.os.killpg') as kill:
                with self.assertRaises(subprocess.TimeoutExpired):
                    CodexProvider(working_memory=folder).run('awareness', context)
                kill.assert_called_once_with(Process.pid, signal.SIGKILL)
            saved = json.loads((Path(folder)/'analyst-failures/timeout.json').read_text())
            self.assertEqual(saved['output'], '{partial')
            self.assertEqual(saved['error_type'], 'TimeoutExpired')

    def test_only_fully_supplied_normalized_events_drop_duplicate_body(self):
        event = {'record_id': 5, 'evidence_ref': 'original:5', 'payload': {'text': 'Literal original body',
            'timestamp': '2026-11-13T12:00:00Z', 'coverage': 'No attachments', 'authority': 'evidence_only'}}
        unparsed = {'evidence_ref': 'non-normalized', 'payload': {'special': 'Keep this source body'}}
        data = {'pending_events': [json.loads(json.dumps(event)), unparsed], 'followup_evidence': evidence_units([event])}
        slim_awareness(data)
        self.assertNotIn('text', data['pending_events'][0]['payload'])
        self.assertEqual(data['pending_events'][0]['payload']['coverage'], 'No attachments')
        self.assertEqual(data['followup_evidence'][0]['text'], 'Literal original body')
        self.assertEqual(data['pending_events'][1], unparsed)
        absent = {'pending_events': [event], 'followup_evidence': []}
        slim_awareness(absent)
        self.assertIn('text', absent['pending_events'][0]['payload'])

    def test_schema_expresses_validator_limits_and_excludes_ineligible_closure(self):
        schema = result_schema({'ref'}, [{'ref':'ref','origin_ref':'origin','closure_eligible':False}])
        props = schema['properties']['followups']['items']['anyOf'][0]['properties']
        self.assertEqual(props['title']['maxLength'], 600)
        self.assertEqual(props['origin_ref']['maxLength'], 500)
        self.assertEqual(props['closure_evidence']['maxItems'], 0)
        self.assertNotIn('closed', props['status']['enum'])
        self.assertEqual(props['evidence_refs']['items']['enum'], ['ref'])
