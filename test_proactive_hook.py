import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from team_runtime import proactive_hook
from team_runtime.proactive import ProactiveStore

SESSION = '11111111-2222-3333-4444-555555555555'


class ProactiveHookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.db = root / 'proactive.sqlite3'
        (root / 'proactive.json').write_text(json.dumps({'db': str(self.db), 'quiet_start': 0, 'quiet_end': 0, 'cooldown_seconds': 3600}))
        (root / 'command.json').write_text(json.dumps({'thread_id': 'desk:claude:' + SESSION}))
        self.profile = {'proactive': {'config': str(root / 'proactive.json')}, 'command_context': {'config': str(root / 'command.json')}}
        store = ProactiveStore(self.db)
        with store.connection:
            store.connection.execute('INSERT INTO nudges VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,?)',
                ('n1', 'topic', 'trigger', 'relevance', 'Check the PR review', 'Reason', '["r1"]', '[]', '{}', .9,
                 time.time(), time.time() + 600, 'pending', '{}'))
        store.close()
        patches = [mock.patch.object(proactive_hook, 'current_mandates', return_value={}),
                   mock.patch.object(proactive_hook, 'current_sources', return_value={})]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        self.temp.cleanup()

    def status(self):
        store = ProactiveStore(self.db)
        try:
            return store.connection.execute("SELECT status, outcome_note FROM nudges WHERE id='n1'").fetchone()
        finally:
            store.close()

    def payload(self, **changes):
        return {'hook_event_name': 'UserPromptSubmit', 'session_id': SESSION} | changes

    def test_central_prompt_claims_and_settles_once(self):
        with mock.patch.object(proactive_hook, 'nudge_valid', return_value=True):
            nudge, store = proactive_hook.claim(self.profile, self.payload())
            self.assertIn('Check the PR review', proactive_hook.context_text(nudge))
            self.assertIn('not Logan speaking', proactive_hook.context_text(nudge))
            store.settle(nudge['id'], 'delivered', note='emitted')
            store.close()
            self.assertEqual(self.status()[0], 'delivered')
            self.assertIsNone(proactive_hook.claim(self.profile, self.payload()))

    def test_other_sessions_events_and_subagents_never_claim(self):
        with mock.patch.object(proactive_hook, 'nudge_valid', return_value=True):
            for payload in (self.payload(session_id='99999999-2222-3333-4444-555555555555'),
                            self.payload(hook_event_name='SessionStart'), self.payload(agent_id='sub')):
                self.assertIsNone(proactive_hook.claim(self.profile, payload))
        self.assertEqual(self.status()[0], 'pending')

    def test_invalid_candidate_fails_without_emission(self):
        with mock.patch.object(proactive_hook, 'nudge_valid', return_value=False):
            self.assertIsNone(proactive_hook.claim(self.profile, self.payload()))
        self.assertEqual(self.status()[0], 'failed')

    def test_abandoned_claim_becomes_uncertain_and_is_not_retried(self):
        store = ProactiveStore(self.db)
        with store.connection:
            store.connection.execute("UPDATE nudges SET status='delivering', attempted_at=? WHERE id='n1'", (time.time() - 600,))
        store.close()
        with mock.patch.object(proactive_hook, 'nudge_valid', return_value=True):
            self.assertIsNone(proactive_hook.claim(self.profile, self.payload()))
        self.assertEqual(self.status()[0], 'uncertain')

    def test_context_hook_appends_and_settles_after_output(self):
        import io
        from team_runtime import context_hook
        root = Path(self.temp.name)
        (root / 'integration.json').write_text('{}')
        profile = self.profile | {'receipts': str(root / 'receipts'), 'integration_config': str(root / 'integration.json')}
        (root / 'profile.json').write_text(json.dumps(profile))
        built = ({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': 'memory'}}, {'source': None})
        stdout = io.StringIO()
        with mock.patch.object(proactive_hook, 'nudge_valid', return_value=True), \
                mock.patch.object(context_hook, 'build', return_value=built), \
                mock.patch('sys.stdin', io.StringIO(json.dumps(self.payload()))), mock.patch('sys.stdout', stdout):
            self.assertEqual(context_hook.main(str(root / 'profile.json')), 0)
        context = json.loads(stdout.getvalue())['hookSpecificOutput']['additionalContext']
        self.assertTrue(context.startswith('memory\n'))
        self.assertIn('Check the PR review', context)
        self.assertEqual(self.status()[0], 'delivered')

    @unittest.skipUnless(Path('/usr/bin/python3').exists(), 'system python unavailable')
    def test_hook_imports_under_system_python(self):
        import subprocess
        result = subprocess.run(['/usr/bin/python3', '-c', 'import team_runtime.context_hook, team_runtime.proactive_hook'],
                                cwd=Path(__file__).resolve().parent, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
