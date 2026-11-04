from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from team_runtime import (
    AuthenticationRequired,
    ConversationTools,
    CursorConflict,
    DecisionProposal,
    Fenced,
    Finding,
    GrantDenied,
    Hole,
    IntakeConflict,
    RoleResult,
    ScopeDenied,
    SourceEvent,
    StaleRevision,
    SyntheticEffectTool,
    SyntheticReadTool,
    TeamRuntime,
    TeamScheduler,
    ToolResult,
    UserPrincipal,
)


CRASH_CHILD = r'''
import json,os,sys
from pathlib import Path
from team_runtime import TeamRuntime,UserPrincipal

class CrashTool:
    name='crash_effect'
    version='1'
    effectful=True
    def __init__(self,path): self.path=Path(path)
    def invoke(self,arguments,*,target):
        self.path.write_text(self.path.read_text()+'effect\n' if self.path.exists() else 'effect\n')
        os._exit(0)

db,info,external=sys.argv[1:]
tool=CrashTool(external)
runtime=TeamRuntime(db,(tool,))
principal=UserPrincipal('user',True,frozenset({'project'}))
target=runtime.register_target(principal,'target','project','exact-v1')
task=runtime.create_task('project','operator','Crash boundary','target')
task=runtime.claim_task(task['task_id'],'owner')
runtime.set_grant(principal,'project','operator','crash_effect',True)
Path(info).write_text(json.dumps({'task_id':task['task_id'],'owner_generation':task['owner_generation'],'target_generation':target['generation']}))
runtime.execute_tool(operation_id='crash-op',task_id=task['task_id'],owner_id='owner',owner_generation=task['owner_generation'],tool_name='crash_effect',arguments={'value':1},target_id='target',target_generation=target['generation'])
'''


class RuntimeCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'team.sqlite3'
        self.principal = UserPrincipal('logan', True, frozenset({'project', 'other'}))

    def runtime(self, tools=()):
        runtime = TeamRuntime(self.db, tools)
        self.addCleanup(runtime.close)
        return runtime


class IntakeTests(RuntimeCase):
    def test_atomic_cursor_event_commit_and_restart_replay(self):
        runtime = TeamRuntime(self.db)
        first = SourceEvent('event-1', 'thread', 1, {'text': 'first'}, 'source:1')
        self.assertEqual(runtime.accept_batch('project', 'source', None, 'cursor-1', (first,)), 1)
        runtime.close()

        runtime = self.runtime()
        self.assertEqual(runtime.accept_batch('project', 'source', None, 'cursor-1', (first,)), 0)
        new = SourceEvent('event-2', 'thread', 2, {'text': 'second'}, 'source:2')
        changed = SourceEvent('event-1', 'thread', 1, {'text': 'changed'}, 'source:1')
        with self.assertRaises(IntakeConflict):
            runtime.accept_batch('project', 'source', 'cursor-1', 'cursor-2', (new, changed))
        self.assertEqual(runtime.current_cursor('project', 'source'), 'cursor-1')
        self.assertEqual([event['event_id'] for event in runtime.pending_events('project')], ['event-1'])
        with self.assertRaises(CursorConflict):
            runtime.accept_batch('project', 'source', None, 'cursor-3', ())

    def test_later_disposition_does_not_hide_an_earlier_pending_hole(self):
        runtime = self.runtime()
        runtime.accept_batch('project', 'source', None, 'cursor-1', (
            SourceEvent('event-1', 'one', 1, {'text': 'one'}, 'source:1'),
            SourceEvent('event-2', 'two', 1, {'text': 'two'}, 'source:2'),
        ))
        runtime.mark_event('event-2', 'processed', 'handled first')
        runtime.accept_batch(
            'project', 'source', 'cursor-1', 'cursor-2',
            (SourceEvent('event-3', 'three', 1, {'text': 'three'}, 'source:3'),),
        )
        self.assertEqual(
            [event['event_id'] for event in runtime.pending_events('project')],
            ['event-1', 'event-3'],
        )


class AuthorityTests(RuntimeCase):
    def test_scoped_corrections_supersede_and_untrusted_inputs_do_not_govern(self):
        runtime = self.runtime()
        runtime.accept_batch(
            'project', 'source', None, 'cursor-1',
            (SourceEvent('event-1', 'preference', 1, {'value': 'wrong'}, 'source:1'),),
        )
        runtime.propose_decision(
            'project', DecisionProposal('style', 'worker guess', 'worker:1'), 'worker'
        )
        self.assertEqual(runtime.decisions('project'), [])
        with self.assertRaises(AuthenticationRequired):
            runtime.admit_correction(
                UserPrincipal('unknown', False, frozenset({'project'})),
                'project', 'style', 'terse', 'user:1',
            )

        first = runtime.admit_correction(
            self.principal, 'project', 'style', 'terse', 'user:1', expected_revision=0
        )
        second = runtime.admit_correction(
            self.principal, 'project', 'style', 'natural', 'user:2', expected_revision=1
        )
        self.assertEqual(runtime.decisions('project', 'style')[0]['value'], 'natural')
        history = runtime.decisions('project', 'style', include_history=True)
        self.assertEqual([decision['value'] for decision in history], ['terse', 'natural'])
        self.assertEqual(history[0]['superseded_by'], second['decision_id'])
        self.assertEqual(second['supersedes'], first['decision_id'])
        self.assertEqual(runtime.decisions('other', 'style'), [])

    def test_competing_authenticated_corrections_use_revision_compare_and_swap(self):
        runtime = self.runtime()
        barrier = threading.Barrier(2)

        def correct(value):
            barrier.wait(timeout=2)
            try:
                return runtime.admit_correction(
                    self.principal, 'project', 'priority', value, f'user:{value}', expected_revision=0
                )['value']
            except StaleRevision:
                return 'stale'

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(correct, ('one', 'two')))
        self.assertEqual(results.count('stale'), 1)
        self.assertIn(runtime.decisions('project', 'priority')[0]['value'], {'one', 'two'})

    def test_user_correction_fences_stale_worker_effect_but_retains_late_result(self):
        board = []
        tool = SyntheticEffectTool(board)
        runtime = self.runtime((tool,))
        runtime.admit_correction(self.principal, 'project', 'route', 'old', 'user:old')
        target = runtime.register_target(self.principal, 'board', 'project', 'board-v1')
        task = runtime.claim_task(
            runtime.create_task('project', 'worker', 'Act on old route', 'board')['task_id'], 'worker-1'
        )
        runtime.set_grant(self.principal, 'project', 'worker', tool.name, True)
        runtime.admit_correction(self.principal, 'project', 'route', 'corrected', 'user:new')

        with self.assertRaises(Fenced):
            runtime.execute_tool(
                operation_id='stale-effect', task_id=task['task_id'], owner_id='worker-1',
                owner_generation=task['owner_generation'], tool_name=tool.name,
                arguments={'route': 'old'}, target_id='board', target_generation=target['generation'],
            )
        commit = runtime.commit_role_result(
            task['task_id'], 'worker-1', task['owner_generation'],
            RoleResult(
                'Finished against old context.',
                findings=(Finding('Old route analysis', ('worker:old',)),),
                proposals=(DecisionProposal('route', 'old', 'worker:old', 1),),
            ),
        )
        self.assertEqual(commit['status'], 'stale_mandate')
        self.assertEqual(runtime.decisions('project', 'route')[0]['value'], 'corrected')
        self.assertEqual(runtime.proposals('project')[-1]['status'], 'stale')
        self.assertEqual(runtime.findings('project')[0]['work_status'], 'stale_mandate')
        self.assertEqual(runtime.findings('project', include_stale=True)[0]['text'], 'Old route analysis')
        self.assertEqual(board, [])
        self.assertIsNone(runtime.effect('stale-effect'))


class SchedulerTests(RuntimeCase):
    def test_two_roles_run_in_parallel_and_one_failure_preserves_other_progress(self):
        runtime = self.runtime()
        runtime.ensure_responsibility('awareness', 'project', 'awareness', 60, 0)
        runtime.ensure_responsibility('coordination', 'project', 'task_coordination', 60, 0)
        barrier = threading.Barrier(2)

        class Provider:
            def run(self, role, context):
                barrier.wait(timeout=2)
                if role == 'task_coordination':
                    raise RuntimeError('synthetic provider failure')
                return RoleResult(
                    'Awareness completed.',
                    findings=(Finding('Usable evidence survived.', ('source:ok',)),),
                )

        outcomes = TeamScheduler(runtime, Provider()).run_due(now=100)
        self.assertEqual({outcome['status'] for outcome in outcomes}, {'complete', 'partial'})
        self.assertEqual(runtime.findings('project')[0]['text'], 'Usable evidence survived.')
        self.assertIn('provider failed: RuntimeError', runtime.holes('project')[0]['description'])
        tasks = runtime.tasks('project')
        self.assertEqual({task['role'] for task in tasks}, {'awareness', 'task_coordination'})
        self.assertEqual({task['status'] for task in tasks}, {'complete', 'partial'})


class EffectBoundaryTests(RuntimeCase):
    def effect_task(self, runtime, role='operator'):
        target = runtime.register_target(self.principal, 'target', 'project', 'identity-v1')
        task = runtime.create_task('project', role, 'Operate exact target', 'target')
        task = runtime.claim_task(task['task_id'], 'owner-a')
        return task, target

    def test_stale_owner_stale_target_and_revoked_grant_are_denied_per_call(self):
        board = []
        tool = SyntheticEffectTool(board)
        runtime = self.runtime((tool,))
        task, target = self.effect_task(runtime)
        runtime.set_grant(self.principal, 'project', 'operator', tool.name, True)
        replacement = runtime.claim_task(task['task_id'], 'owner-b')
        with self.assertRaises(Fenced):
            runtime.execute_tool(
                operation_id='old-owner', task_id=task['task_id'], owner_id='owner-a',
                owner_generation=task['owner_generation'], tool_name=tool.name, arguments={},
                target_id='target', target_generation=target['generation'],
            )
        current_target = runtime.register_target(self.principal, 'target', 'project', 'identity-v2')
        with self.assertRaises(Fenced):
            runtime.execute_tool(
                operation_id='old-target', task_id=task['task_id'], owner_id='owner-b',
                owner_generation=replacement['owner_generation'], tool_name=tool.name, arguments={},
                target_id='target', target_generation=target['generation'],
            )
        with self.assertRaises(Fenced):
            runtime.execute_tool(
                operation_id='retargeted-task', task_id=task['task_id'], owner_id='owner-b',
                owner_generation=replacement['owner_generation'], tool_name=tool.name, arguments={},
                target_id='target', target_generation=current_target['generation'],
            )
        current_task = runtime.claim_task(
            runtime.create_task('project', 'operator', 'Operate replacement target', 'target')['task_id'],
            'owner-c',
        )
        receipt = runtime.execute_tool(
            operation_id='allowed', task_id=current_task['task_id'], owner_id='owner-c',
            owner_generation=current_task['owner_generation'], tool_name=tool.name,
            arguments={'value': 'one'}, target_id='target', target_generation=current_target['generation'],
        )
        self.assertEqual(receipt['status'], 'verified_success')
        runtime.set_grant(self.principal, 'project', 'operator', tool.name, False)
        with self.assertRaises(GrantDenied):
            runtime.execute_tool(
                operation_id='revoked', task_id=current_task['task_id'], owner_id='owner-c',
                owner_generation=current_task['owner_generation'], tool_name=tool.name, arguments={},
                target_id='target', target_generation=current_target['generation'],
            )
        self.assertEqual(tool.calls, 1)
        self.assertIsNone(runtime.effect('old-owner'))
        self.assertIsNone(runtime.effect('old-target'))
        self.assertIsNone(runtime.effect('retargeted-task'))
        self.assertIsNone(runtime.effect('revoked'))

    def test_partial_success_and_lost_confirmation_are_durable_and_not_replayed(self):
        partial_board = []
        partial = SyntheticEffectTool(partial_board, status='partial_success')

        class LostTool:
            name = 'lost_effect'
            version = '1'
            effectful = True

            def __init__(self):
                self.effects = []

            def invoke(self, arguments, *, target):
                self.effects.append(dict(arguments))
                raise RuntimeError('confirmation channel lost')

        lost = LostTool()
        runtime = self.runtime((partial, lost))
        task, target = self.effect_task(runtime)
        runtime.set_grant(self.principal, 'project', 'operator', partial.name, True)
        runtime.set_grant(self.principal, 'project', 'operator', lost.name, True)
        arguments = dict(
            task_id=task['task_id'], owner_id='owner-a', owner_generation=task['owner_generation'],
            target_id='target', target_generation=target['generation'],
        )
        partial_receipt = runtime.execute_tool(
            operation_id='partial', tool_name=partial.name, arguments={'one': 1}, **arguments
        )
        self.assertEqual(partial_receipt['status'], 'partial_success')
        self.assertEqual(partial_receipt['output']['missing'], ['secondary-index'])
        other_target = runtime.register_target(self.principal, 'other-target', 'project', 'other-v1')
        other_task = runtime.claim_task(
            runtime.create_task('project', 'operator', 'Independent target', 'other-target')['task_id'], 'owner-a'
        )
        arguments = dict(task_id=other_task['task_id'], owner_id='owner-a',
                         owner_generation=other_task['owner_generation'], target_id='other-target',
                         target_generation=other_target['generation'])
        uncertain = runtime.execute_tool(
            operation_id='lost', tool_name=lost.name, arguments={'two': 2}, **arguments
        )
        self.assertEqual(uncertain['status'], 'uncertain')
        self.assertEqual(len(lost.effects), 1)
        repeated = runtime.execute_tool(
            operation_id='lost', tool_name=lost.name, arguments={'two': 2}, **arguments
        )
        self.assertEqual(repeated['status'], 'uncertain')
        self.assertEqual(len(lost.effects), 1)

    def test_real_process_crash_after_effect_recovers_attempt_as_uncertain_without_replay(self):
        info = Path(self.temp.name) / 'info.json'
        external = Path(self.temp.name) / 'external.txt'
        subprocess.run(
            [sys.executable, '-c', CRASH_CHILD, str(self.db), str(info), str(external)],
            cwd=Path(__file__).parent, check=True, timeout=10,
        )
        details = json.loads(info.read_text())

        class ResumeTool:
            name = 'crash_effect'
            version = '1'
            effectful = True

            def __init__(self):
                self.calls = 0

            def invoke(self, arguments, *, target):
                self.calls += 1
                return ToolResult('verified_success')

        tool = ResumeTool()
        runtime = self.runtime((tool,))
        recovered = runtime.effect('crash-op')
        self.assertEqual(recovered['status'], 'uncertain')
        self.assertIsNone(recovered['receipt_id'])
        repeated = runtime.execute_tool(
            operation_id='crash-op', task_id=details['task_id'], owner_id='owner',
            owner_generation=details['owner_generation'], tool_name='crash_effect',
            arguments={'value': 1}, target_id='target',
            target_generation=details['target_generation'],
        )
        self.assertEqual(repeated['status'], 'uncertain')
        self.assertEqual(tool.calls, 0)
        self.assertEqual(external.read_text(), 'effect\n')


class ConversationAndDemoTests(RuntimeCase):
    def test_context_status_and_exact_intent_are_native_tool_seams(self):
        runtime = self.runtime()
        tools = ConversationTools(runtime)
        names = [schema['name'] for schema in tools.schemas()]
        self.assertEqual(names, ['team_context', 'team_status', 'team_recall', 'team_record'])
        for schema in tools.schemas():
            self.assertNotIn('authenticated', schema['input_schema']['properties'])
        text = 'Please keep watching this project and tell me naturally when it changes.'
        recorded = runtime.record_user_intent(self.principal, 'project', text, 'native:turn:1')
        self.assertEqual(recorded['text'], text)
        self.assertEqual(tools.call('team_context', {'scope': 'project'}, self.principal)['mandate_revision'], 1)
        self.assertEqual(tools.call('team_status', {'scope': 'project'}, self.principal)['scope'], 'project')
        with self.assertRaises(AuthenticationRequired):
            runtime.record_user_intent(
                UserPrincipal('model', False, frozenset({'project'})),
                'project', 'untrusted', 'model:1',
            )
        with self.assertRaises(ScopeDenied):
            tools.call('team_context', {'scope': 'other'}, UserPrincipal('user', True, frozenset({'project'})))

    def test_documented_cli_runs_the_synthetic_end_to_end_slice(self):
        demo_db = Path(self.temp.name) / 'demo.sqlite3'
        result = subprocess.run(
            [sys.executable, '-m', 'team_runtime', 'demo', '--db', str(demo_db)],
            cwd=Path(__file__).parent, check=True, text=True, capture_output=True, timeout=10,
        )
        output = json.loads(result.stdout)
        self.assertEqual(output['decision']['value'], 'natural conversation')
        self.assertEqual(output['open_commitment']['status'], 'open')
        self.assertEqual({item['status'] for item in output['role_outcomes']}, {'complete', 'partial'})
        self.assertEqual(output['read_status'], 'verified_success')
        self.assertEqual(output['effect_status'], 'verified_success')
        self.assertEqual(output['conversation_tools'], ['team_context', 'team_status', 'team_recall', 'team_record'])
        self.assertTrue(demo_db.exists())
        reopened = TeamRuntime(demo_db)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.decisions('demo', 'reporting_style')[0]['value'], 'natural conversation')
        self.assertEqual(reopened.commitments('demo')[0]['status'], 'open')


if __name__ == '__main__':
    unittest.main()
