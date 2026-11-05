import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from team_runtime.working_memory import load_memory
from team_runtime.native_provider import CodexProvider
from team_runtime.models import RoleContext
from team_runtime.context_hook import build


class WorkingMemoryTests(unittest.TestCase):
    def test_document_poll_ignores_timestamp_only_changes(self):
        from team_runtime.sources import ContextFileSource
        import os
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'standup.md'
            path.write_text('Logan owns ML; Kevelin owns genotyper.')
            source = ContextFileSource('standup', 'work', path)
            first = source.poll(None)
            os.utime(path, None)
            self.assertIsNone(source.poll(first.cursor))
            path.write_text('ML handoff complete, pending consumer validation.')
            self.assertIsNotNone(source.poll(first.cursor))

    def test_scope_and_corrupt_memory_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'work-seed.json'
            path.write_text(json.dumps({'scope': 'personal', 'facts': []}))
            self.assertEqual(load_memory(folder, 'work')['seed']['availability'], 'unavailable')
            path.write_text('{')
            self.assertEqual(load_memory(folder, 'work')['seed']['availability'], 'unavailable')

    def test_seed_reaches_analyst_and_rolling_brief_preserves_provenance(self):
        with tempfile.TemporaryDirectory() as folder:
            seed = {'scope': 'work', 'facts': [{'text': 'Logan owns ML integration', 'evidence_refs': ['session:1']}]}
            (Path(folder) / 'work-seed.json').write_text(json.dumps(seed))
            class Process:
                returncode = 0
                def __init__(self, command, **kwargs):
                    self.output = Path(command[command.index('--output-last-message') + 1])
                def communicate(self, payload, timeout):
                    data = json.loads(payload.split(b'CONTEXT_JSON:\n', 1)[1])
                    assert data['working_memory']['seed']['facts'] == seed['facts']
                    self.output.write_text(json.dumps({'summary': 'working state', 'findings': seed['facts'], 'holes': []}))
            context = RoleContext('task', 'work', 'awareness', 2, (), (), (), (), (), ())
            with patch('team_runtime.native_provider.subprocess.Popen', Process):
                provider = CodexProvider(working_memory=folder)
                result = provider.run('awareness', context)
            self.assertFalse((Path(folder) / 'work-brief.json').exists())
            task = {'role': 'awareness', 'scope': 'work', 'mandate_revision': 2}
            provider.publish(task, result, {'status': 'stale_mandate'})
            self.assertFalse((Path(folder) / 'work-brief.json').exists())
            provider.publish(task, result, {'status': 'complete', 'commit_id': 'verified'})
            brief = load_memory(folder, 'work')['brief']
            self.assertEqual(brief['facts'], seed['facts'])
            self.assertEqual(brief['mandate_revision'], 2)

    def test_hook_prioritizes_project_context_and_keeps_omitted_original_locator(self):
        with tempfile.TemporaryDirectory() as folder:
            seed = {'scope': 'work', 'facts': [{'text': 'Logan owns ML integration', 'evidence_refs': ['session:1']}]
                    + [{'text': 'long record ' * 100, 'evidence_refs': ['session:2']} for _ in range(20)]}
            (Path(folder) / 'work-seed.json').write_text(json.dumps(seed))
            profile = {'project': folder, 'working_memory': folder, 'memory_sockets': {'work': '/none'}}
            payload = {'cwd': folder, 'session_id': '00000000-0000-4000-8000-000000000001', 'hook_event_name': 'UserPromptSubmit'}
            with patch('team_runtime.context_hook.visual_context', return_value=''):
                output, receipt = build(profile, payload, {}, fetch=lambda _: [{'scope': 'work', 'availability': 'available', 'records': {'findings': ['irrelevant new notification']}}])
            text = output['hookSpecificOutput']['additionalContext']
            self.assertIn('Logan owns ML integration', text)
            self.assertIn(str(Path(folder) / 'work-seed.json'), text)
            self.assertNotIn('irrelevant new notification', text)
            self.assertLess(receipt['bytes'], 12000)

    def test_hook_marks_stale_brief_and_retains_gap_count(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'work-brief.json').write_text(json.dumps({
                'scope': 'work', 'mandate_revision': 2, 'facts': [{'text': 'Older claim', 'evidence_refs': ['source:old']}],
                'gaps': [{'text': 'Missing current confirmation'}]}))
            profile = {'project': folder, 'working_memory': folder, 'memory_sockets': {'work': '/none'}}
            payload = {'cwd': folder, 'session_id': '00000000-0000-4000-8000-000000000001', 'hook_event_name': 'UserPromptSubmit'}
            with patch('team_runtime.context_hook.visual_context', return_value=''):
                output, _ = build(profile, payload, {}, fetch=lambda _: [
                    {'scope': 'work', 'availability': 'available', 'mandate_revision': 3}])
            text = output['hookSpecificOutput']['additionalContext']
            self.assertIn('"freshness":"older_mandate"', text)
            self.assertIn('"gaps_count":1', text)
