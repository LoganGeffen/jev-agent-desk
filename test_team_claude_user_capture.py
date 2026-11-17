import json
from pathlib import Path
import tempfile
import unittest

from team_runtime.session_sources import LocalClaudeUserSource
from team_runtime.sources import SourceCoverageError, sources_from_config

SESSION = '1fb4b2ea-53c0-4f36-b89f-e139f628bd7c'


class ClaudeUserCaptureTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.project = Path(self.folder.name) / 'project'
        self.project.mkdir()
        self.root = Path(self.folder.name) / 'projects'
        (self.root / 'project-dir').mkdir(parents=True)
        self.path = self.root / 'project-dir' / (SESSION + '.jsonl')
        self.config = {'kind': 'native_user', 'id': 'native-user-claude', 'provider': 'claude', 'session_id': SESSION,
                       'project': str(self.project), 'after_uuid': 'launch', 'claude_projects': str(self.root)}

    def tearDown(self):
        self.folder.cleanup()

    def write(self, *rows):
        with self.path.open('a') as stream:
            for row in rows:
                stream.write(json.dumps({'sessionId': SESSION, 'cwd': str(self.project), **row}) + '\n')

    def user(self, uuid, content, **extra):
        return {'type': 'user', 'uuid': uuid, 'timestamp': '2026-11-17T21:00:00Z', 'message': {'role': 'user', 'content': content}, **extra}

    def test_captures_only_typed_turns_after_launch_floor_incrementally(self):
        self.write(self.user('early', 'before launch'), self.user('launch', 'Delegated launch brief'),
                   self.user('meta', 'injected', isMeta=True), self.user('side', 'subagent', isSidechain=True),
                   self.user('tool', [{'type': 'tool_result', 'content': 'output'}]),
                   self.user('cmd', '<command-name>/compact</command-name>'),
                   {'type': 'assistant', 'uuid': 'reply', 'message': {'role': 'assistant', 'content': 'hi'}},
                   self.user('real', 'please move work analysts to haiku'))
        source = LocalClaudeUserSource('native-user-claude', 'work', self.config)
        batch = source.poll(None)
        self.assertEqual([e.payload['text'] for e in batch.events], ['please move work analysts to haiku'])
        event = batch.events[0]
        self.assertEqual(event.evidence_ref, f'native-user:{SESSION}/real/0')
        self.assertEqual((event.payload['kind'], event.payload['provider']), ('native_user_text', 'claude'))
        self.assertIsNone(source.poll(batch.cursor))
        self.write(self.user('next', [{'type': 'text', 'text': 'and keep Codex on work'}]))
        later = source.poll(batch.cursor)
        self.assertEqual([e.payload['text'] for e in later.events], ['and keep Codex on work'])

    def test_missing_floor_and_project_change_fail_closed(self):
        self.write(self.user('other', 'no launch here'))
        with self.assertRaisesRegex(SourceCoverageError, 'anchor missing'):
            LocalClaudeUserSource('native-user-claude', 'work', self.config).poll(None)
        self.path.unlink()
        self.write(self.user('launch', 'brief'))
        with self.path.open('a') as stream:
            stream.write(json.dumps({'sessionId': SESSION, 'cwd': '/elsewhere', **self.user('moved', 'text')}) + '\n')
        with self.assertRaisesRegex(SourceCoverageError, 'project changed'):
            LocalClaudeUserSource('native-user-claude', 'work', self.config).poll(None)

    def test_config_routes_claude_capture_with_user_principal(self):
        self.write(self.user('launch', 'brief'))
        [source] = sources_from_config({'scope': 'work', 'sources': [self.config]})
        self.assertIsInstance(source, LocalClaudeUserSource)
        self.assertEqual(source.principal.scopes, frozenset({'work'}))


if __name__ == '__main__':
    unittest.main()
