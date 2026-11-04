import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from team_runtime.sources import AgentRunsSource, GitHubSource, GitSource, SourceCoverageError, snapshot_batch
from team_runtime import TeamRuntime


class SourceTests(unittest.TestCase):
    def test_snapshot_restart_and_reversion_have_distinct_revisions(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'db'
            runtime = TeamRuntime(path)
            batch = snapshot_batch('s', 'p', None, {'v': 1}, 'ref')
            runtime.accept_batch('p', 's', None, batch.cursor, batch.events)
            runtime.close()
            runtime = TeamRuntime(path)
            self.addCleanup(runtime.close)
            cursor = runtime.current_cursor('p', 's')
            self.assertIsNone(snapshot_batch('s', 'p', cursor, {'v': 1}, 'ref'))
            second = snapshot_batch('s', 'p', cursor, {'v': 2}, 'ref')
            third = snapshot_batch('s', 'p', second.cursor, {'v': 1}, 'ref')
            self.assertEqual(third.events[0].revision, 3)
            self.assertNotEqual(third.events[0].event_id, batch.events[0].event_id)

    def test_git_tracks_changes_without_reading_file_contents_or_untracked_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            def git(*args):
                subprocess.run(['git', '-C', temporary, *args], check=True, capture_output=True)
            git('init')
            (path / 'tracked.txt').write_text('initial')
            git('add', 'tracked.txt')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.test', 'commit', '-m', 'initial')
            source = GitSource('git', 'project', path)
            first = source.poll(None)
            self.assertIsNone(source.poll(first.cursor))
            (path / 'tracked.txt').write_text('private file content')
            (path / '.env').write_text('DO_NOT_INGEST=private')
            changed = source.poll(first.cursor)
            self.assertIn('tracked.txt', repr(changed.events))
            self.assertNotIn('private', repr(changed.events))
            self.assertNotIn('.env', repr(changed.events))

    def test_agent_runs_filter_project_and_exclude_prompts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for index, project in enumerate(['/project', '/other']):
                run = root / str(index)
                run.mkdir()
                (run / 'RUN.json').write_text(json.dumps({'cwd': project, 'task': 'private prompt'}))
                (run / 'STATUS.json').write_text(json.dumps({'run_id': str(index), 'state': 'running', 'summary': 'private result'}))
            source = AgentRunsSource('runs', 'project', root, '/project')
            batch = source.poll(None)
            self.assertEqual(len(batch.events[0].payload['runs']), 1)
            self.assertNotIn('private', repr(batch.events))
            self.assertIsNone(source.poll(batch.cursor))
            (root / '0' / 'STATUS.json').write_text('{')
            with self.assertRaises(ValueError):
                source.poll(batch.cursor)

    def test_agent_run_fifo_and_symlink_fail_without_blocking(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run = root / 'run'
            run.mkdir()
            os.mkfifo(run / 'RUN.json')
            source = AgentRunsSource('runs', 'p', root, '/project')
            with self.assertRaises(SourceCoverageError):
                source.poll(None)
            (run / 'RUN.json').unlink()
            (run / 'RUN.json').symlink_to('/dev/zero')
            with self.assertRaises(OSError):
                source.poll(None)

    def test_github_pagination_does_not_accept_partial_failure(self):
        source = GitHubSource('gh', 'project', 'owner/repo')
        row = {'number': 1, 'title': 'test', 'state': 'open', 'html_url': 'https://example.test/1', 'updated_at': 'now', 'body': 'excluded'}
        count = 0
        def fake(command, **kwargs):
            nonlocal count
            count += 1
            kwargs['stdout'].write(json.dumps([row] * 100 if count == 1 else []).encode())
            return subprocess.CompletedProcess(command, 0 if count == 1 else 1)
        with patch('team_runtime.sources.subprocess.run', side_effect=fake):
            with self.assertRaises(SourceCoverageError):
                source.poll(None)
        self.assertEqual(count, 2)

    def test_github_retains_only_metadata_and_empty_baseline_is_real(self):
        source = GitHubSource('gh', 'project', 'owner/repo')
        def fake(command, **kwargs):
            kwargs['stdout'].write(b'[]')
            return subprocess.CompletedProcess(command, 0)
        with patch('team_runtime.sources.subprocess.run', side_effect=fake):
            first = source.poll(None)
            self.assertEqual(first.events[0].payload['items'], [])
            self.assertIsNone(source.poll(first.cursor))


if __name__ == '__main__':
    unittest.main()
