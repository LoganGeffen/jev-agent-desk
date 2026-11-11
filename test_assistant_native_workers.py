from pathlib import Path
import tempfile
import threading
import unittest

from team_runtime.assistant_native_workers import NativeWorkerGateway
from team_runtime.assistant_workers import WorkerUnavailable
from team_runtime.runtime import TeamRuntime
from team_runtime.voice_switch_types import Target


class Backend:
    socket_identity = (1, 2, 1000)
    connected = True

    def __init__(self):
        self.calls = []
        self.events = []
        self.condition = threading.Condition()
        self.fail = False

    def validate(self, target):
        return {'id': target.thread_id, 'status': {'type': 'busy'}}

    def call(self, method, params):
        self.calls.append((method, params))
        if self.fail:
            raise TimeoutError()
        return {'queuedSubmission': {'id': 'q1'}}


class Driver:
    valid = True

    def validate(self, target):
        if not self.valid:
            raise WorkerUnavailable('Changed process')


class NativeWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime = TeamRuntime(Path(self.tmp.name) / 'state.sqlite')
        self.addCleanup(self.runtime.close)
        self.backend, self.driver = Backend(), Driver()
        self.gateway = NativeWorkerGateway(self.runtime, self.backend, self.driver)
        target = Target('ml', 'ML', (), 'thread1', self.tmp.name, 'shared', '/tmp/test',
                        'session', '@1', '%1', 'pid:generation', self.tmp.name)
        self.binding = self.gateway.bind(target)

    def test_exact_literal_queue_does_not_touch_terminal_draft(self):
        text = 'Keep samples 17–24 excluded.\nLeave the rerun working.'
        self.assertEqual(self.gateway.submit(self.binding, text, 'op')['status'], 'submitted')
        self.assertEqual(self.backend.calls[0][0], 'thread/queue/add')
        self.assertEqual(self.backend.calls[0][1]['input'][0]['text'], text)
        self.assertTrue(self.gateway.submit(self.binding, text, 'op')['replayed'])
        self.assertEqual(len(self.backend.calls), 1)

    def test_uncertain_delivery_cannot_retry_and_replacement_refused(self):
        self.backend.fail = True
        self.assertEqual(self.gateway.submit(self.binding, 'rerun', 'op')['status'], 'uncertain')
        self.backend.fail = False
        self.assertEqual(self.gateway.submit(self.binding, 'rerun', 'op')['status'], 'uncertain')
        self.assertEqual(len(self.backend.calls), 1)
        self.driver.valid = False
        with self.assertRaises(WorkerUnavailable):
            self.gateway.submit(self.binding, 'more', 'new')

    def test_only_selected_worker_events_imported(self):
        self.backend.events = [
            {'_seq': 1, 'method': 'item/completed', 'params': {'threadId': 'other', 'item': {'type': 'agentMessage', 'text': 'unrelated'}}},
            {'_seq': 2, 'method': 'item/completed', 'params': {'threadId': 'thread1', 'item': {'type': 'agentMessage', 'text': 'private fact', 'id': 'answer'}}},
        ]
        result = self.gateway.poll(self.binding)
        self.assertEqual(len(result['events']), 1)
        self.assertEqual(result['events'][0]['text'], 'private fact')
        self.assertEqual(self.gateway.poll(self.binding, result['cursor'])['events'], [])
        self.backend.connected = False
        with self.assertRaises(WorkerUnavailable):
            self.gateway.poll(self.binding, result['cursor'])


if __name__ == '__main__':
    unittest.main()
