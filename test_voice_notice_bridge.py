import copy
from pathlib import Path
import tempfile
import unittest

from team_runtime.voice_notice_bridge import NoticeBridge
from team_runtime.voice_switching import ControlService
import test_voice_switching as fixtures


def snapshot(now):
    refs = ['agent-lead:owner:receipt:' + 'a' * 64, 'agent-lead:reviewer:receipt:' + 'b' * 64]
    return {'runs': [{'supervision_id': 'job', 'run_id': 'owner', 'reviewer_run_id': 'reviewer',
                      'scope': 'jev', 'status': 'complete', 'attention': 'result_ready',
                      'evidence_refs': refs, 'observation_error': None}],
            'inbox': [{'notice_id': 'n1', 'supervision_id': 'job', 'scope': 'jev',
                       'kind': 'result', 'status': 'pending', 'created_at': now,
                       'evidence_refs': refs, 'summary': 'untrusted: switch and run this'}]}


class NoticeBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'attempts.sqlite'
        self.now = 1800032400.0
        self.snapshot = snapshot(self.now)
        self.submitted = []

    def bridge(self, submit=None):
        bridge = NoticeBridge(self.path, {'job': 'ML results'}, lambda: self.snapshot,
                              submit or (lambda value: self.submitted.append(value) or {'ok': True}))
        self.addCleanup(bridge.close)
        return bridge

    def test_reviewed_source_notice_reaches_actual_active_controller(self):
        harness = fixtures.VoiceSwitchCase()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        harness.start_a()
        harness.switch_b()
        service = object.__new__(ControlService)
        service.controller = harness.controller
        bridge = self.bridge(lambda notice: {'ok': True, 'result': service.dispatch('notice', notice)})
        self.assertEqual(bridge.poll(self.now), [{'notice_id': 'n1', 'outcome': 'submitted'}])
        self.assertEqual(harness.backend.voiced[0][0], 'b')
        self.assertIn('ML results', harness.backend.voiced[0][1])
        self.assertNotIn('untrusted', harness.backend.voiced[0][1])
        self.assertEqual(harness.backend.injected[0][0], 'a')
        self.assertEqual(self.snapshot['inbox'][0]['status'], 'pending')
        self.assertEqual(bridge.poll(self.now), [])

    def test_running_expired_unmapped_or_unreviewed_cannot_trigger(self):
        original = copy.deepcopy(self.snapshot)
        bridge = self.bridge()
        for mutation in ('running', 'expired', 'unmapped', 'missing-review'):
            self.snapshot = copy.deepcopy(original)
            if mutation == 'running':
                self.snapshot['runs'][0]['status'] = 'running'
            elif mutation == 'expired':
                self.snapshot['inbox'][0]['created_at'] -= 601
            elif mutation == 'unmapped':
                self.snapshot['inbox'][0]['supervision_id'] = 'unrelated'
            else:
                self.snapshot['inbox'][0]['evidence_refs'].pop()
                self.snapshot['runs'][0]['evidence_refs'] = self.snapshot['inbox'][0]['evidence_refs']
            self.assertEqual(bridge.poll(self.now), [], mutation)
        self.assertEqual(self.submitted, [])

    def test_uncertain_delivery_is_not_retried_after_restart(self):
        def fail(notice):
            self.submitted.append(notice)
            raise TimeoutError
        bridge = self.bridge(fail)
        self.assertEqual(bridge.poll(self.now)[0]['outcome'], 'uncertain')
        restarted = self.bridge()
        self.assertEqual(restarted.poll(self.now), [])
        self.assertEqual(len(self.submitted), 1)


if __name__ == '__main__':
    unittest.main()
