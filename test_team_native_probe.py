import json
from pathlib import Path
import tempfile
import unittest

from probe_team_native import AppServer, ProbeFailure, ProbeStore


class NativeProbeBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / 'probe.sqlite3'
        self.store = ProbeStore(self.path)
        self.addCleanup(lambda: self.store.close())
        self.store.authorize('directive', 'thread', 'Exact synthetic direction.')
        self.store.bind('thread', 'turn', 'directive')

    def call(self, tool='team_ack_directive', args=None, **overrides):
        return {'threadId': 'thread', 'turnId': 'turn', 'callId': 'call', 'tool': tool,
                'arguments': {'directive_id': 'directive'} if args is None else args, **overrides}

    def test_wrong_thread_or_turn_never_writes(self):
        for fields in ({'threadId': 'replacement'}, {'turnId': 'stale'}):
            with self.assertRaises(ProbeFailure):
                self.store.handle(self.call(**fields))
        self.assertEqual(self.store.db.execute('SELECT acknowledged FROM directives').fetchone()[0], 0)

    def test_model_cannot_create_directive_or_change_exact_text(self):
        for args in ({'directive_id': 'invented'}, {'directive_id': 'directive', 'text': 'Changed'}):
            with self.assertRaises(ProbeFailure):
                self.store.handle(self.call(args=args))
        self.assertEqual(self.store.db.execute('SELECT text,acknowledged FROM directives').fetchone(),
                         ('Exact synthetic direction.', 0))

    def test_duplicate_call_returns_receipt_without_second_record(self):
        first = self.store.handle(self.call())
        self.assertEqual(self.store.handle(self.call()), first)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM calls').fetchone()[0], 1)
        self.assertEqual(len(self.store.events), 1)
        with self.assertRaises(ProbeFailure):
            self.store.handle(self.call(tool='team_read_state', args={}))

    def test_new_call_id_cannot_rebind_old_directive_to_new_turn(self):
        self.store.handle(self.call())
        self.store.bind('thread', 'new-turn')
        with self.assertRaises(ProbeFailure):
            self.store.handle(self.call(turnId='new-turn', callId='new-call'))

    def test_receipt_and_exact_text_survive_store_restart(self):
        self.store.handle(self.call())
        self.store.close()
        self.store = ProbeStore(self.path)
        self.store.bind('thread', 'resumed-turn')
        result = self.store.handle(self.call(tool='team_read_state', args={}, turnId='resumed-turn', callId='read'))
        self.assertEqual(result['directives'], [{'directive_id': 'directive',
                         'text': 'Exact synthetic direction.', 'acknowledged': True}])

    def test_write_failure_cannot_return_success(self):
        self.store.db.execute("CREATE TRIGGER deny_receipt BEFORE INSERT ON calls BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.handle(self.call())
        self.assertEqual(self.store.db.execute('SELECT acknowledged FROM directives').fetchone()[0], 0)
        self.assertEqual(self.store.events, [])

    def test_unknown_tools_and_extra_read_fields_are_rejected(self):
        for params in (self.call(tool='send_email'), self.call(tool='team_read_state', args={'account': 'other'}),
                       self.call(namespace='untrusted'), self.call(callId='')):
            with self.assertRaises(ProbeFailure):
                self.store.handle(params)

    def test_callback_queued_before_start_response_binds_before_execution(self):
        class FakeServer(AppServer):
            def __init__(self, messages):
                super().__init__(None, 1)
                self.incoming = iter(messages)
                self.sent = []

            def receive(self, deadline):
                return next(self.incoming)

            def send(self, message):
                self.sent.append(message)

        self.store.authorize('second', 'thread', 'Another exact direction.')
        callback = {'id': 'server-call', 'method': 'item/tool/call', 'params': self.call(
            args={'directive_id': 'second'}, turnId='next-turn', callId='second-call')}
        server = FakeServer([callback, {'id': 1, 'result': {'turn': {'id': 'next-turn'}}},
            {'method': 'turn/completed', 'params': {'threadId': 'thread', 'turn': {'id': 'next-turn', 'status': 'completed'}}}])
        result = server.turn('thread', 'Synthetic prompt', self.store, 'second')
        self.assertEqual(result['status'], 'completed')
        receipt = next(item for item in server.sent if item.get('id') == 'server-call')['result']
        self.assertTrue(receipt['success'])
        self.assertEqual(json.loads(receipt['contentItems'][0]['text'])['directive_id'], 'second')


if __name__ == '__main__':
    unittest.main()
