from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import uuid

from team_runtime.assistant_delegation import DelegationCoordinator, DelegationRefused, RequestConflict
from team_runtime.models import UserPrincipal
from team_runtime.runtime import TeamRuntime
from team_runtime.supervision import EvidenceRejected, SupervisionStore, read_run

ROOT = str(uuid.uuid4())
USER = UserPrincipal('logan', True, frozenset({'project'}))


def write_run(run_root: Path, *, mission: str, cwd: str, agent='claude', root=ROOT, state='running',
              is_worktree=True) -> dict:
    run_id = str(uuid.uuid4())
    directory = run_root / run_id
    directory.mkdir()
    task = {'schema_version': 1, 'run_id': run_id, 'name': 'lead', 'mission': mission,
            'mission_sha256': hashlib.sha256(mission.encode()).hexdigest(), 'acceptance_criteria': ['done']}
    run = {'schema_version': 1, 'run_id': run_id, 'agent': agent, 'name': 'lead', 'model': 'opus',
           'effort': 'high', 'cwd': cwd, 'run_dir': str(directory), 'orchestration_root': root,
           'provider_session_id': str(uuid.uuid4()) if agent == 'claude' else None,
           'identity_mode': 'preallocated' if agent == 'claude' else 'provider_generated_unobserved',
           'git': {'is_worktree': is_worktree, 'branch': 'feat/x'}, 'branch': 'feat/x',
           'tmux': {'socket': f"agent-lead-{run_id.replace('-', '')}", 'session': 'lead',
                    'window': f'lead-{run_id[:8]}', 'target': 'lead:0.0', 'pane_id': '%0'}}
    status = {'schema_version': 1, 'run_id': run_id, 'state': state}
    for name, value in (('TASK.json', task), ('RUN.json', run), ('STATUS.json', status)):
        (directory / name).write_text(json.dumps(value))
    return run | {'status': status}


def finish(run_root: Path, run_id: str, outcome: str, summary: str, remaining=()):
    directory = run_root / run_id
    receipt = {'run_id': run_id, 'outcome': outcome, 'summary': summary, 'remaining_work': list(remaining),
               'receipt_validated': True, 'ended_at': '2026-11-11T03:00:00+00:00'}
    (directory / 'RECEIPT.json').write_text(json.dumps(receipt))
    (directory / 'STATUS.json').write_text(json.dumps({'run_id': run_id, 'state': outcome}))


class FakeRunner:
    """Stands in for `agent-lead start`: records the request and writes a run record like create_run."""

    def __init__(self, run_root: Path):
        self.run_root = run_root
        self.calls = []
        self.fail: BaseException | None = None
        self.write_before_fail = False
        self.state = 'queued'

    def start(self, request):
        self.calls.append(dict(request))
        if self.fail is not None:
            if self.write_before_fail:
                write_run(self.run_root, mission=request['mission'], cwd=request['cwd'], agent=request['agent'],
                          root=request['orchestration_root'])
            raise self.fail
        return write_run(self.run_root, mission=request['mission'], cwd=request['cwd'], agent=request['agent'],
                         root=request['orchestration_root'], state=self.state)


class FakeValidator:
    def __init__(self):
        self.rejected: set[str] = set()
        self.calls = []

    def validate(self, run):
        self.calls.append(run['run_id'])
        if run['run_id'] in self.rejected:
            raise EvidenceRejected('agent-lead rejected the run receipt')
        raw = (run['directory'] / 'RECEIPT.json').read_bytes()
        return json.loads(raw), hashlib.sha256(raw).hexdigest()


class DelegationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.run_root = self.base / 'runs'
        self.run_root.mkdir()
        self.worktrees = {name: self.base / name for name in ('wt-a', 'wt-b', 'wt-c', 'main')}
        for path in self.worktrees.values():
            path.mkdir()
        self.db = self.base / 'team.sqlite3'
        self.runner = FakeRunner(self.run_root)
        self.validator = FakeValidator()
        self.open()

    def open(self):
        self.runtime = TeamRuntime(self.db)
        self.addCleanup(self.runtime.close)
        self.coordinator = DelegationCoordinator(
            self.runtime, run_root=self.run_root, orchestration_root=ROOT, runner=self.runner,
            validator=self.validator, worktree_probe=self.probe)

    def reopen(self):
        self.runtime.close()
        self.open()

    def probe(self, path):
        return {'toplevel': str(Path(path).resolve()), 'linked': Path(path).name != 'main'}

    def intent(self, text='Delegate the chart rerun.', principal=USER):
        return self.runtime.record_user_intent(principal, 'project', text, 'assistant:conv:event')['intent_id']

    def assign(self, intent_id, label='chart-rerun', worktree='wt-a', **changes):
        arguments = dict(intent_id=intent_id, label=label, mission='Rerun the chart excluding samples 17-24.',
                         acceptance_criteria=['Report the drop with evidence.'],
                         worktree=str(self.worktrees[worktree]), agent='claude')
        arguments.update(changes)
        return self.coordinator.assign(USER, 'project', **arguments)

    def authorize(self):
        self.coordinator.authorize_host(USER, 'project')

    def test_provenance_and_host_grant_are_required_before_any_launch(self):
        with self.assertRaises(DelegationRefused) as missing:
            self.assign('intent_made_up_by_model_prose')
        self.assertEqual(missing.exception.code, 'provenance_rejected')
        other = UserPrincipal('someone-else', True, frozenset({'project'}))
        foreign = self.intent(principal=other)
        with self.assertRaises(DelegationRefused):
            self.assign(foreign)
        result = self.assign(self.intent())
        self.assertEqual((result['status'], result['reason']), ('not_started', 'not_authorized'))
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.runtime.task(result['assignment']['task_id'])['status'], 'partial')

    def test_launch_binds_exact_run_identity_and_reports_speakability_truthfully(self):
        self.authorize()
        intent = self.intent()
        result = self.assign(intent)
        self.assertEqual(result['status'], 'running')
        item = result['assignment']
        binding = item['binding']
        request = self.runner.calls[0]
        self.assertEqual(request['orchestration_root'], ROOT)
        self.assertIn(item['operation_id'], request['mission'])
        self.assertIn('Delegate the chart rerun.', request['mission'])
        self.assertEqual(binding['cwd'], str(self.worktrees['wt-a']))
        self.assertEqual(binding['tmux']['target'], 'lead:0.0')
        self.assertFalse(binding['speakability']['live_input'])
        self.assertIn('new process from history', binding['speakability']['resume'])
        effect = self.runtime.effect(item['operation_id'])
        self.assertEqual(effect['status'], 'verified_success')
        self.assertEqual(effect['output']['run_id'], item['run_id'])
        self.assertEqual(effect['target_id'], item['target_id'])

        again = self.assign(intent)
        self.assertEqual(again['status'], 'existing')
        self.assertEqual(len(self.runner.calls), 1)
        with self.assertRaises(RequestConflict):
            self.assign(intent, mission='Something else entirely.')
        with self.assertRaises(DelegationRefused) as duplicate:
            self.assign(self.intent('Also rerun it.'))
        self.assertEqual(duplicate.exception.code, 'duplicate')
        self.assertEqual(len(self.runner.calls), 1)

    def test_uncertain_launch_is_never_retried_and_fences_the_worktree(self):
        self.authorize()
        self.runner.fail = TimeoutError('agent-lead start timed out')
        self.runner.write_before_fail = True
        intent = self.intent()
        result = self.assign(intent)
        self.assertEqual(result['status'], 'launch_uncertain')
        self.assertEqual(self.runtime.effect(result['assignment']['operation_id'])['status'], 'uncertain')
        self.runner.fail = None
        self.assertEqual(self.assign(intent)['status'], 'existing')
        with self.assertRaises(DelegationRefused) as busy:
            self.assign(self.intent('Another task.'), label='other', worktree='wt-a')
        self.assertEqual(busy.exception.code, 'worktree_busy')
        self.assertEqual(len(self.runner.calls), 1)
        checks = self.coordinator.context_checks('project')
        self.assertEqual(checks[0]['check'], 'root_reconciliation_required')

        reconciled = self.coordinator.reconcile_launch(result['assignment']['assignment_id'])
        self.assertEqual(reconciled['status'], 'running')
        self.assertEqual(reconciled['assignment']['status_reason'], 'reconciled_from_run_root')
        self.assertEqual(len(self.runner.calls), 1)

    def test_crash_during_launch_recovers_as_uncertain_without_relaunch(self):
        self.authorize()
        self.runner.fail = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.assign(self.intent())
        self.reopen()
        [recovered] = self.coordinator.recovered
        self.assertEqual(recovered['status'], 'launch_uncertain')
        self.assertIn('after restart', recovered['assignment']['status_reason'])
        self.assertEqual(len(self.runner.calls), 1)
        reconciled = self.coordinator.reconcile_launch(recovered['assignment']['assignment_id'])
        self.assertEqual((reconciled['status'], reconciled['matches']), ('launch_uncertain', []))

    def test_stale_mandate_between_task_and_launch_does_not_launch(self):
        self.authorize()
        claim = self.runtime.claim_task

        def claim_then_user_speaks(task_id, owner_id):
            claimed = claim(task_id, owner_id)
            self.intent('Actually, after three.')
            return claimed

        self.runtime.claim_task = claim_then_user_speaks
        result = self.assign(self.intent())
        self.assertEqual((result['status'], result['reason']), ('not_started', 'stale_mandate'))
        self.assertEqual(self.runner.calls, [])

    def test_isolation_cap_and_preexisting_runs_prevent_duplicate_launch(self):
        self.authorize()
        with self.assertRaises(DelegationRefused) as main:
            self.assign(self.intent(), worktree='main')
        self.assertEqual(main.exception.code, 'worktree_not_isolated')
        existing = write_run(self.run_root, mission='Root launched this already.', cwd=str(self.worktrees['wt-b']))
        with self.assertRaises(DelegationRefused) as busy:
            self.assign(self.intent(), label='b', worktree='wt-b')
        self.assertEqual(busy.exception.code, 'worktree_busy')
        self.assertIn(existing['run_id'], busy.exception.detail)
        self.assertEqual(self.assign(self.intent(), label='a', worktree='wt-a')['status'], 'running')
        with self.assertRaises(DelegationRefused) as cap:
            self.assign(self.intent(), label='c', worktree='wt-c')
        self.assertEqual(cap.exception.code, 'capacity')
        self.assertEqual(len(self.runner.calls), 1)

        tracked = self.coordinator.track_existing(USER, 'project', intent_id=self.intent(), label='b',
                                                  run_id=existing['run_id'])
        self.assertEqual(tracked['status'], 'running')
        self.assertEqual(tracked['assignment']['launched_by'], 'preexisting')
        capacity = self.coordinator.capacity()
        self.assertEqual((capacity['owned_active'], capacity['unbound_root_runs'], capacity['available']),
                         (2, [], 0))
        self.assertEqual(len(self.runner.calls), 1)

    def test_blocked_receipt_surfaces_once_and_reassignment_needs_newer_intent(self):
        self.authorize()
        first_intent = self.intent()
        item = self.assign(first_intent)['assignment']
        self.coordinator.tick()
        self.assertEqual(self.coordinator.notices('project'), [])
        before_blocker = self.intent('Earlier unrelated note.')
        finish(self.run_root, item['run_id'], 'blocked', 'Calibration data is missing.', ['Need the raw export.'])
        [observed] = self.coordinator.tick()
        self.assertEqual(observed['status'], 'blocked')
        self.assertTrue(observed['evidence_refs'][0].startswith(f"agent-lead:{item['run_id']}:receipt:"))
        self.coordinator.tick()
        [notice] = self.coordinator.notices('project')
        self.assertEqual(notice['kind'], 'blocker')
        self.assertIn('Need the raw export.', notice['summary'])
        # The intent recorded after launch advanced the mandate, so the retained blocker hole is not current.
        self.assertEqual(observed['result_commit_status'], 'stale_mandate')
        holes = self.runtime.holes('project', include_stale=True)
        self.assertIn('Calibration data is missing.', holes[0]['description'])
        self.assertEqual(self.coordinator.context_checks('project')[0]['check'], 'blocked_needs_direction')

        with self.assertRaises(DelegationRefused) as unnamed:
            self.assign(self.intent('Try again.'))
        self.assertEqual(unnamed.exception.code, 'context_check_required')
        with self.assertRaises(RequestConflict):
            self.assign(first_intent, supersedes=item['assignment_id'])
        with self.assertRaises(DelegationRefused) as stale:
            self.assign(before_blocker, supersedes=item['assignment_id'])
        self.assertEqual(stale.exception.code, 'stale_authority')
        retry = self.assign(self.intent('Use the raw export and rerun.'), supersedes=item['assignment_id'])
        self.assertEqual(retry['status'], 'running')
        self.assertEqual(self.coordinator.assignment(item['assignment_id'])['superseded_by'],
                         retry['assignment']['assignment_id'])
        self.assertEqual(len(self.runner.calls), 2)

    def test_receipt_validated_result_is_owner_complete_and_notice_is_submitted_once(self):
        self.authorize()
        item = self.assign(self.intent())['assignment']
        finish(self.run_root, item['run_id'], 'complete', 'Rerun shows a three-point drop.')
        [observed] = self.coordinator.tick()
        self.assertEqual(observed['status'], 'owner_complete')
        self.assertIn('not independently reviewed', observed['status_reason'])
        self.assertEqual(observed['result_commit_status'], 'complete')
        findings = self.runtime.findings('project')
        self.assertEqual(findings[0]['text'], 'Rerun shows a three-point drop.')
        notice = self.coordinator.claim_notice('project')
        self.assertEqual(notice['kind'], 'result')
        self.assertIsNone(self.coordinator.claim_notice('project'))
        settled = self.coordinator.settle_notice('project', notice['notice_id'], 'submitted')
        self.assertEqual(settled['status'], 'submitted')
        self.assertEqual(self.coordinator.notices('project'), [])
        context = self.coordinator.context('project')
        self.assertEqual(context['delegations'][0]['status'], 'owner_complete')
        self.assertFalse(context['delegations'][0]['binding']['speakability']['live_input'])

    def test_invalid_receipt_or_changed_run_identity_is_rejected(self):
        self.authorize()
        first = self.assign(self.intent(), label='a', worktree='wt-a')['assignment']
        self.coordinator.max_heavyweight = 2
        second = self.assign(self.intent(), label='b', worktree='wt-b')['assignment']
        finish(self.run_root, first['run_id'], 'complete', 'Claims done.')
        self.validator.rejected.add(first['run_id'])
        task = json.loads((self.run_root / second['run_id'] / 'TASK.json').read_text())
        task['mission'] = task['mission'] + ' tampered'
        task['mission_sha256'] = hashlib.sha256(task['mission'].encode()).hexdigest()
        (self.run_root / second['run_id'] / 'TASK.json').write_text(json.dumps(task))
        self.coordinator.tick()
        self.assertEqual(self.coordinator.assignment(first['assignment_id'])['status'], 'evidence_rejected')
        self.assertEqual(self.coordinator.assignment(second['assignment_id'])['status'], 'evidence_rejected')
        self.assertEqual({notice['kind'] for notice in self.coordinator.notices('project')}, {'blocker'})
        self.assertEqual(self.runtime.findings('project'), [])

    def test_stale_mandate_after_launch_is_a_context_check_not_a_silent_result(self):
        self.authorize()
        item = self.assign(self.intent())['assignment']
        correction = self.runtime.admit_correction(USER, 'project', 'internal_review', 'after three', 'assistant:c:e')
        finish(self.run_root, item['run_id'], 'complete', 'Rerun done.')
        [observed] = self.coordinator.tick()
        self.assertEqual(observed['status'], 'owner_complete')
        self.assertEqual(observed['result_commit_status'], 'stale_mandate')
        [check] = [c for c in self.coordinator.context_checks('project')
                   if c['check'] == 'mandate_advanced_since_assignment']
        self.assertEqual(check['result_commit_status'], 'stale_mandate')
        self.assertIn(correction['decision_id'], [change['ref'] for change in check['changes']])

    def test_required_review_uses_existing_supervision_without_a_second_notice(self):
        self.authorize()
        item = self.assign(self.intent(), review_required=True)['assignment']
        finish(self.run_root, item['run_id'], 'complete', 'Owner says done.')
        [observed] = self.coordinator.tick()
        self.assertEqual((observed['status'], observed['status_reason']),
                         ('awaiting_review', 'review not registered with supervisor'))
        self.assertEqual(self.coordinator.notices('project'), [])
        self.assertEqual(self.runtime.findings('project'), [])

        reviewer = write_run(self.run_root, mission=f"Review owner run {item['run_id']}.",
                             cwd=str(self.worktrees['wt-c']))
        store = SupervisionStore(self.runtime)
        owner_run, reviewer_run = read_run(self.run_root, item['run_id']), read_run(self.run_root, reviewer['run_id'])
        principal = UserPrincipal('root', True, frozenset({'project'}))
        registered = store.register(principal, owner_run, reviewer_run, 'native:root/turn',
                                    {'id': 'cmd-1', 'revision': 1, 'objective': 'Chart rerun'})
        self.coordinator.tick()
        self.assertEqual(self.coordinator.assignment(item['assignment_id'])['status'], 'awaiting_review')
        store.transition(registered['supervision_id'], status='complete', attention='result_ready',
                         task_status='complete', owner_state='complete', reviewer_state='complete',
                         notice_kind='result', notice_summary='Owner says done. Independent review passed.')
        [observed] = self.coordinator.tick()
        self.assertEqual(observed['status'], 'reviewed_complete')
        self.assertEqual(self.coordinator.notices('project'), [])
        self.assertEqual(len(store.notices('project')), 1)
        self.assertIn('Independent review passed.', self.runtime.findings('project')[0]['text'])

    def test_delivering_notice_becomes_uncertain_after_restart(self):
        self.authorize()
        item = self.assign(self.intent())['assignment']
        finish(self.run_root, item['run_id'], 'complete', 'Done.')
        self.coordinator.tick()
        notice = self.coordinator.claim_notice('project')
        self.reopen()
        [after] = self.coordinator.notices('project')
        self.assertEqual((after['notice_id'], after['status']), (notice['notice_id'], 'uncertain'))
        self.assertIsNone(self.coordinator.claim_notice('project'))


if __name__ == '__main__':
    unittest.main()
