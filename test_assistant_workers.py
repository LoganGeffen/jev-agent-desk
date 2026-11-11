import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

from team_runtime.assistant_workers import StreamWorkerGateway, WorkerUnavailable
from team_runtime.runtime import TeamRuntime


FIXTURE = '''import json,sys,time
session=sys.argv[1]
print(json.dumps({'type':'system','subtype':'init','session_id':session,'model':'synthetic-worker'}),flush=True)
for line in sys.stdin:
 item=json.loads(line)
 text=item['message']['content']
 if text=='delay': time.sleep(.3)
 print(json.dumps({'type':'assistant','session_id':session,'message':{'content':[{'type':'text','text':text}], 'model':'synthetic-worker'}}),flush=True)
 print(json.dumps({'type':'result','session_id':session,'is_error':False,'result':text}),flush=True)
'''


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runtime = TeamRuntime(self.root / 'state.sqlite')
        self.addCleanup(self.runtime.close)
        self.gateway = StreamWorkerGateway(self.runtime)
        script = self.root / 'worker.py'
        script.write_text(FIXTURE)
        self.binding = self.gateway._launch('test', self.root,
                    [sys.executable, '-u', str(script), 'fixture-session'], 'fixture-session')
        self.addCleanup(self.stop)

    def stop(self):
        try:
            self.gateway.close(self.binding)
        except WorkerUnavailable:
            pass

    def wait_results(self, count):
        end = time.monotonic() + 3
        while time.monotonic() < end:
            result = self.gateway.poll(self.binding)
            events = [x for x in result['events'] if x['payload']['type'] == 'result']
            if len(events) >= count:
                return events
            time.sleep(.01)
        self.fail('worker result timeout')

    def test_same_live_worker_continues_after_focus_changes(self):
        self.gateway.submit(self.binding, 'delay', 'op1')
        self.gateway.submit(self.binding, 'private detail', 'op2')
        results = self.wait_results(2)
        self.assertEqual([r['payload']['text'] for r in results], ['delay', 'private detail'])
        self.assertEqual(self.gateway.inspect(self.binding)['binding'], self.binding)

    def test_submission_idempotency_and_changed_identity(self):
        first = self.gateway.submit(self.binding, 'hello', 'op')
        second = self.gateway.submit(self.binding, 'hello', 'op')
        self.assertEqual(first['status'], 'submitted')
        self.assertTrue(second['replayed'])
        self.wait_results(1)
        self.assertEqual(len([e for e in self.gateway.poll(self.binding)['events']
                              if e['payload']['type'] == 'result']), 1)
        with self.assertRaises(ValueError):
            self.gateway.submit(self.binding, 'changed', 'op')
        changed = {**self.binding, 'generation': 2}
        with self.assertRaises(WorkerUnavailable):
            self.gateway.submit(changed, 'hello', 'new')

    def test_restart_reads_evidence_but_does_not_claim_attachment(self):
        self.gateway.submit(self.binding, 'private fact', 'op')
        self.wait_results(1)
        replacement = StreamWorkerGateway(self.runtime)
        result = replacement.poll(self.binding)
        self.assertFalse(result['same_live_process'])
        self.assertEqual(result['status'], 'gone')
        self.assertTrue(any(e['payload'].get('text') == 'private fact' for e in result['events']))
        with self.assertRaises(WorkerUnavailable):
            replacement.submit(self.binding, 'more', 'new')

    def test_pagination_does_not_skip_events(self):
        item = self.gateway.workers[self.binding['worker_id']]
        self.wait_ready()
        for i in range(130):
            self.gateway._append(item, {'type': 'assistant', 'text': str(i)})
        first = self.gateway.poll(self.binding)
        self.assertEqual(len(first['events']), 100)
        second = self.gateway.poll(self.binding, first['cursor'])
        self.assertEqual(len(second['events']), 31)

    def wait_ready(self):
        end = time.monotonic() + 2
        while time.monotonic() < end:
            if self.gateway.inspect(self.binding)['activity'] == 'ready':
                return
            time.sleep(.01)
        self.fail('init timeout')


if __name__ == '__main__':
    unittest.main()
