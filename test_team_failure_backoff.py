from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from team_runtime.models import RoleResult, SourceEvent
from team_runtime.runtime import TeamRuntime
from team_runtime.scheduler import TeamScheduler


class FailureBackoffTests(unittest.TestCase):
    def test_failures_back_off_exponentially_until_a_successful_commit(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = TeamRuntime(Path(folder) / 'db'); self.addCleanup(runtime.close)
            runtime.accept_batch('work', 'mail', None, 'one', (SourceEvent('e1', 'e1', 1, {'text': 'hello'}, 'mail:1'),))
            runtime.ensure_responsibility('aware', 'work', 'awareness', 300, 0)
            outcome = {'fail': True}
            class Provider:
                def run(self, role, context):
                    if outcome['fail']:
                        raise RuntimeError('usage limit')
                    return RoleResult('ok', followup_reviewed_refs=[u['ref'] for u in context.followup_evidence])
            scheduler = TeamScheduler(runtime, Provider()); self.addCleanup(scheduler.close)
            clock = [1000.0]
            with patch('team_runtime.runtime.time.time', side_effect=lambda: clock[0]):
                self.assertEqual(len(scheduler.run_due(clock[0])), 1)
                backoff = runtime.connection.execute('SELECT failures,until FROM responsibility_backoff').fetchone()
                self.assertEqual((backoff['failures'], backoff['until']), (1, 1060.0))
                runtime.accept_batch('work', 'mail', 'one', 'two', (SourceEvent('e2', 'e2', 1, {'text': 'again'}, 'mail:2'),))
                self.assertEqual(runtime.schedule_due(now=1059, require_events=True), [])
                clock[0] = 1061.0
                self.assertEqual(len(scheduler.run_due(clock[0])), 1)
                backoff = runtime.connection.execute('SELECT failures,until FROM responsibility_backoff').fetchone()
                self.assertEqual((backoff['failures'], backoff['until']), (2, 1181.0))
                self.assertEqual(runtime.schedule_due(now=1180, require_events=True), [])
                self.assertEqual(runtime.connection.execute("SELECT next_run_at FROM responsibilities").fetchone()[0], 1181.0)
                clock[0] = 1182.0
                outcome['fail'] = False
                result = scheduler.run_due(clock[0])[0]
                self.assertEqual(result['consumed_events'], 2)
                self.assertIsNone(runtime.connection.execute('SELECT 1 FROM responsibility_backoff').fetchone())

    def test_restart_clears_backoff(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = TeamRuntime(Path(folder) / 'db')
            runtime.connection.execute("INSERT INTO responsibility_backoff VALUES ('aware', 3, 9e18, 'usage limit')")
            runtime.connection.commit(); runtime.close()
            runtime = TeamRuntime(Path(folder) / 'db'); self.addCleanup(runtime.close)
            self.assertIsNone(runtime.connection.execute('SELECT 1 FROM responsibility_backoff').fetchone())

    def test_backoff_is_capped_at_fifteen_minutes(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = TeamRuntime(Path(folder) / 'db'); self.addCleanup(runtime.close)
            runtime.ensure_responsibility('aware', 'work', 'awareness', 300, 0)
            runtime.connection.execute("INSERT INTO responsibility_backoff VALUES ('aware', 9, 0, NULL)")
            runtime.connection.commit()
            runtime.accept_batch('work', 'mail', None, 'one', (SourceEvent('e1', 'e1', 1, {'text': 'hi'}, 'mail:1'),))
            [task] = runtime.schedule_due(now=10, require_events=True)
            with patch('team_runtime.runtime.time.time', return_value=100.0):
                runtime.fail_task(task['task_id'], task['owner_id'], task['owner_generation'], 'timeout')
            self.assertEqual(runtime.connection.execute('SELECT failures,until FROM responsibility_backoff').fetchone()[:], (10, 1000.0))


if __name__ == '__main__':
    unittest.main()
