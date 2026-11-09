import tempfile
import unittest
from pathlib import Path

from team_runtime.proactive_delivery import InputJournal, deliver, destination_idle
from team_runtime.proactive_inputs import is_registered_input
from team_runtime.sources import SourceCoverageError


class Client:
    def __init__(self, journal, busy=False, fail=False):
        self.journal, self.busy, self.fail = journal, busy, fail
        self.events, self.calls = [], []

    def call(self, method, params):
        self.calls.append((method, params))
        if method == 'thread/read':
            return {'thread': {'id': 'thread', 'cwd': '/tmp', 'status': {'type': 'active' if self.busy else 'idle'}}}
        if method == 'thread/queue/list':
            return {'data': []}
        if method == 'thread/queue/add':
            identifier = params['clientUserMessageId']
            assert self.journal.db.execute('SELECT 1 FROM automated_inputs WHERE message_id=?', (identifier,)).fetchone()
            if self.fail:
                raise TimeoutError()
            self.events = [
                {'method': 'item/completed', 'params': {'threadId': 'thread', 'turnId': 'turn', 'item': {'clientId': identifier}}},
                {'method': 'item/completed', 'params': {'threadId': 'thread', 'turnId': 'turn', 'item': {'type': 'agentMessage', 'text': 'Suggestion'}}},
                {'method': 'turn/completed', 'params': {'threadId': 'thread', 'turn': {'id': 'turn', 'status': 'completed'}}},
            ]
            return {'queuedSubmission': {'id': 'queue'}}
        raise AssertionError(method)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'inputs.db'
        self.journal = InputJournal(self.path)
        self.config = {'thread_id': 'thread', 'project': '/tmp'}
        self.candidate = dict(id='nudge', text='hello', reason='why', evidence_refs=['ref'], provenance=[], expires_at=9999999999)

    def tearDown(self):
        self.journal.close()
        self.temp.cleanup()

    def test_authenticated_provenance_only(self):
        content = [{'type': 'text', 'text': 'Automated awareness observation'}]
        identifier = self.journal.register('thread', 'nudge', content)
        item = {'client_id': identifier, 'content': content}
        self.assertTrue(is_registered_input(self.path, 'thread', item))
        self.assertFalse(is_registered_input(self.path, 'thread', dict(item, client_id='human')))
        with self.assertRaises(SourceCoverageError):
            is_registered_input(self.path, 'other-thread', item)
        with self.assertRaises(SourceCoverageError):
            is_registered_input(self.path, 'thread', dict(item, content=[{'type': 'text', 'text': 'changed'}]))

    def test_completed_output_and_registration_before_send(self):
        client = Client(self.journal)
        self.assertEqual(deliver(client, self.journal, self.config, self.candidate, lambda _: True)[0], 'delivered')

    def test_busy_does_not_submit(self):
        client = Client(self.journal, busy=True)
        self.assertEqual(deliver(client, self.journal, self.config, self.candidate, lambda _: True)[0], 'failed')
        self.assertEqual(len(client.calls), 1)

    def test_uncertain_send_never_retries(self):
        client = Client(self.journal, fail=True)
        self.assertEqual(deliver(client, self.journal, self.config, self.candidate, lambda _: True)[0], 'uncertain')
        self.assertEqual(sum(m == 'thread/queue/add' for m, _ in client.calls), 1)

    def test_destination_mismatch_blocks(self):
        with self.assertRaises(ValueError):
            destination_idle(Client(self.journal), dict(self.config, project='/other'))


class NativeIntakeTests(unittest.TestCase):
    def test_automation_advances_cursor_without_becoming_user_intent(self):
        import json
        from test_team_session_sources import THREAD, meta, user
        from team_runtime.session_sources import LocalNativeUserSource
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            day = root / '2026/11/08'
            day.mkdir(parents=True)
            path = day / f'rollout-{THREAD}.jsonl'
            journal = InputJournal(root / 'journal.db')
            automated = user('b', 'Automated awareness observation')
            item = automated['payload']['item']
            item['client_id'] = journal.register(THREAD, 'candidate', item['content'])
            journal.close()
            path.write_text(''.join(json.dumps(r) + '\n' for r in [meta(), user('a', 'anchor'), automated, user('c', 'Automated awareness observation')]))
            source = LocalNativeUserSource('native', 'work', {'thread_id': THREAD, 'project': '/project', 'codex_sessions': str(root), 'after_turn_id': 'a', 'automated_input_registry': str(root / 'journal.db')})
            result = source.poll(None)
            self.assertEqual([e.payload['text'] for e in result.events], ['anchor', 'Automated awareness observation'])
            self.assertIsNone(source.poll(result.cursor))
