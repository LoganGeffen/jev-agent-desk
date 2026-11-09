from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid

from team_runtime.cli import run_service
from team_runtime.runtime import TeamRuntime
from team_runtime.supervision import AgentLeadValidator, BackgroundSupervisor, SupervisionStore, read_run


class EmptySource:
    source_id = 'empty'
    scope = 'project'

    def poll(self, _cursor):
        return None


class EmptyProvider:
    def run(self, _role, _context):
        raise AssertionError('no unchanged source should launch analysis')


def run_fixture_service(config_path: str) -> None:
    run_service(
        Path(config_path),
        source_factory=lambda _config: (EmptySource(),),
        provider_factory=lambda _timeout: EmptyProvider(),
    )


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError('condition was not reached before timeout')


class BackgroundSupervisionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.run_root = self.root / 'runs'
        self.run_root.mkdir()
        self.owner_id = str(uuid.uuid4())
        self.reviewer_id = str(uuid.uuid4())
        self.owner = self.write_run(self.owner_id, name='owner')
        self.reviewer = self.write_run(
            self.reviewer_id,
            name='reviewer',
            mission=f'Independently review owner run {self.owner_id}.',
        )
        self.validator = self.root / 'agent-lead-fixture'
        self.validator.write_text(
            '#!/usr/bin/env python3\n'
            'import json,sys\n'
            'from pathlib import Path\n'
            'args=sys.argv[1:]\n'
            'config=Path(args[args.index("--config")+1])\n'
            'run_id=args[-1]\n'
            'root=Path(json.loads(config.read_text())["state_root"])\n'
            'path=root/run_id/"RECEIPT.json"\n'
            'valid=False\n'
            'if path.exists():\n'
            ' value=json.loads(path.read_text())\n'
            ' valid=value.get("run_id")==run_id and value.get("receipt_validated") is True\n'
            'print(json.dumps({"run_id":run_id,"valid":valid,"errors":[]}))\n'
            'raise SystemExit(0 if valid else 2)\n'
        )
        self.validator.chmod(0o700)
        self.validator_config = self.root / 'agent-lead.json'
        self.validator_config.write_text(json.dumps({'state_root': str(self.run_root)}))
        self.command_cli = self.root / 'jev-command-fixture'
        self.command_cli.write_text(
            '#!/usr/bin/env python3\n'
            'import json\n'
            'print(json.dumps({"tasks":[{"id":"command-task-1","revision":3,'
            '"objective":"Implement the authorized delegated task.","status":"running"}]}))\n'
        )
        self.command_cli.chmod(0o700)
        self.command_config = self.root / 'command.json'
        self.command_config.write_text('{}')
        self.db = self.root / 'team.sqlite3'
        self.control_socket = self.root / 'state' / 'supervision.sock'
        self.read_socket = self.root / 'state' / 'monitor.sock'
        self.supervision_config = {
            'socket': str(self.control_socket),
            'run_root': str(self.run_root),
            'agent_lead': str(self.validator),
            'agent_lead_config': str(self.validator_config),
            'command_cli': str(self.command_cli),
            'command_config': str(self.command_config),
            'poll_seconds': 0.02,
            'principal_id': 'root-orchestrator',
        }

    def write_run(self, run_id, *, name, mission='Implement the bounded task.'):
        directory = self.run_root / run_id
        directory.mkdir()
        task = {
            'schema_version': 1,
            'run_id': run_id,
            'name': name,
            'mission': mission,
            'mission_sha256': hashlib.sha256(mission.encode()).hexdigest(),
            'acceptance_criteria': ['Produce checked evidence.'],
        }
        run = {
            'schema_version': 1,
            'run_id': run_id,
            'agent': 'codex',
            'provider_session_id': str(uuid.uuid4()),
            'cwd': str(self.root),
            'run_dir': str(directory),
        }
        status = {'schema_version': 1, 'run_id': run_id, 'state': 'running'}
        for filename, value in (('TASK.json', task), ('RUN.json', run), ('STATUS.json', status)):
            (directory / filename).write_text(json.dumps(value, sort_keys=True))
        return directory

    @staticmethod
    def finish(directory: Path, outcome='complete', *, ended_at='2026-11-09T17:00:00+00:00',
               review_owner: Path | None = None):
        run = json.loads((directory / 'RUN.json').read_text())
        checks = [{'name': 'fixture', 'status': 'pass', 'detail': 'checked'}]
        if review_owner is not None:
            owner_run = json.loads((review_owner / 'RUN.json').read_text())
            owner_digest = hashlib.sha256((review_owner / 'RECEIPT.json').read_bytes()).hexdigest()
            checks.append({
                'name': f"review:{owner_run['run_id']}:receipt:{owner_digest}",
                'status': 'pass',
                'detail': 'Owner result and acceptance evidence independently passed.',
            })
        receipt = {
            'schema_version': 1,
            'run_id': run['run_id'],
            'outcome': outcome,
            'summary': f'{directory.name} {outcome}.',
            'evidence': ['fixture evidence'],
            'checks': checks,
            'mutations': [],
            'remaining_work': [] if outcome != 'blocked' else ['Needs direction.'],
            'agent': run['agent'],
            'provider_session_id': run['provider_session_id'],
            'started_at': '2026-11-09T16:00:00+00:00',
            'ended_at': ended_at,
            'process_exit_code': 0,
            'receipt_validated': True,
        }
        (directory / 'RECEIPT.json').write_text(json.dumps(receipt, sort_keys=True))
        status = {'schema_version': 1, 'run_id': run['run_id'], 'state': outcome,
                  'receipt_validated': True}
        (directory / 'STATUS.json').write_text(json.dumps(status, sort_keys=True))

    def supervisor(self, runtime):
        return BackgroundSupervisor(runtime, self.supervision_config, 'project')

    def register(self, supervisor, **changes):
        arguments = {
            'owner_run_id': self.owner_id,
            'reviewer_run_id': self.reviewer_id,
            'authority_ref': 'native:thread/turn-1',
            'linked_task_id': 'command-task-1',
        }
        arguments.update(changes)
        return supervisor.register(arguments)

    def test_progress_is_silent_and_only_reviewed_completion_enters_inbox_once(self):
        runtime = TeamRuntime(self.db)
        self.addCleanup(runtime.close)
        supervisor = self.supervisor(runtime)
        registered = self.register(supervisor)

        supervisor.tick()
        self.assertEqual(supervisor.store.notices('project'), [])
        self.assertEqual(supervisor.store.runs('project')[0]['attention'], 'quiet')

        self.finish(self.owner)
        supervisor.tick()
        self.assertEqual(supervisor.store.notices('project'), [])
        self.assertEqual(supervisor.store.runs('project')[0]['status'], 'awaiting_review')

        self.finish(self.reviewer, ended_at='2026-11-09T17:00:01+00:00',
                    review_owner=self.owner)
        supervisor.tick()
        supervisor.tick()
        notices = supervisor.store.notices('project')
        self.assertEqual(len(notices), 1)
        self.assertEqual((notices[0]['kind'], notices[0]['status']), ('result', 'pending'))
        state = runtime.status('project')
        self.assertEqual(state['supervised_runs'][0]['task_id'], registered['task_id'])
        self.assertEqual(state['supervised_runs'][0]['authority_ref'], 'native:thread/turn-1')
        self.assertEqual(state['supervised_runs'][0]['status'], 'complete')
        self.assertEqual(state['result_inbox'][0]['summary'], notices[0]['summary'])

    @unittest.skipUnless(Path('/home/logan/bin/agent-lead').is_file(), 'installed agent-lead unavailable')
    def test_installed_agent_lead_validates_disposable_receipt(self):
        self.finish(self.owner)
        config = self.root / 'installed-agent-lead.json'
        config.write_text(json.dumps({'schema_version': 1, 'state_root': str(self.run_root)}))

        receipt, digest = AgentLeadValidator(
            '/home/logan/bin/agent-lead', config
        ).validate(read_run(self.run_root, self.owner_id))

        self.assertEqual(receipt['outcome'], 'complete')
        self.assertEqual(len(digest), 64)

    def test_reviewer_failure_is_actionable_and_cannot_complete_task(self):
        runtime = TeamRuntime(self.db)
        self.addCleanup(runtime.close)
        supervisor = self.supervisor(runtime)
        self.register(supervisor)
        self.finish(self.owner)
        self.finish(self.reviewer, outcome='failed', ended_at='2026-11-09T17:00:01+00:00')

        supervisor.tick()

        run = supervisor.store.runs('project')[0]
        self.assertEqual((run['status'], run['attention'], run['task_status']),
                         ('review_failed', 'root_action', 'blocked'))
        notice = supervisor.store.notices('project')[0]
        self.assertEqual(notice['kind'], 'blocker')
        self.assertIn('unverified', notice['summary'])

    def test_completed_reviewer_without_receipt_bound_pass_cannot_complete(self):
        runtime = TeamRuntime(self.db)
        self.addCleanup(runtime.close)
        supervisor = self.supervisor(runtime)
        self.register(supervisor)
        self.finish(self.owner)
        self.finish(self.reviewer, ended_at='2026-11-09T17:00:01+00:00')

        supervisor.tick()

        run = supervisor.store.runs('project')[0]
        self.assertEqual((run['status'], run['attention']), ('review_failed', 'root_action'))
        self.assertIn('receipt-bound pass verdict', supervisor.store.notices('project')[0]['summary'])

    def test_review_bound_to_stale_owner_receipt_cannot_complete(self):
        runtime = TeamRuntime(self.db)
        self.addCleanup(runtime.close)
        supervisor = self.supervisor(runtime)
        self.register(supervisor)
        self.finish(self.owner)
        self.finish(self.reviewer, ended_at='2026-11-09T17:00:01+00:00',
                    review_owner=self.owner)
        receipt = json.loads((self.owner / 'RECEIPT.json').read_text())
        receipt['summary'] = 'Owner result changed after review.'
        (self.owner / 'RECEIPT.json').write_text(json.dumps(receipt, sort_keys=True))

        supervisor.tick()

        self.assertEqual(supervisor.store.runs('project')[0]['status'], 'review_failed')
        self.assertEqual(supervisor.store.notices('project')[0]['kind'], 'blocker')

    def test_transient_observation_gap_recovers_without_notification(self):
        runtime = TeamRuntime(self.db)
        self.addCleanup(runtime.close)
        supervisor = self.supervisor(runtime)
        self.register(supervisor)
        (self.owner / 'STATUS.json').write_text('{')

        supervisor.tick()

        gap = supervisor.store.runs('project')[0]
        self.assertEqual((gap['status'], gap['attention'], gap['observation_error']),
                         ('authorized', 'quiet', 'ValueError'))
        self.assertEqual(supervisor.store.notices('project'), [])
        (self.owner / 'STATUS.json').write_text(json.dumps({
            'schema_version': 1, 'run_id': self.owner_id, 'state': 'running'
        }))

        supervisor.tick()

        recovered = supervisor.store.runs('project')[0]
        self.assertEqual((recovered['status'], recovered['observation_error']), ('running', None))
        self.assertEqual(supervisor.store.notices('project'), [])

    def test_authorized_reviewer_revision_reuses_owner_and_task(self):
        runtime = TeamRuntime(self.db)
        self.addCleanup(runtime.close)
        supervisor = self.supervisor(runtime)
        registered = self.register(supervisor)
        self.finish(self.owner)
        self.finish(self.reviewer, outcome='failed', ended_at='2026-11-09T17:00:01+00:00')
        supervisor.tick()
        replacement_id = str(uuid.uuid4())
        replacement = self.write_run(
            replacement_id, name='replacement-reviewer',
            mission=f'Independently review owner run {self.owner_id}.',
        )

        revised = supervisor.revise_review({
            'owner_run_id': self.owner_id,
            'reviewer_run_id': replacement_id,
            'authority_ref': 'native:thread/turn-2',
        })

        self.assertEqual(revised['task_id'], registered['task_id'])
        self.assertEqual(revised['owner_id'], registered['owner_id'])
        self.assertEqual((revised['status'], revised['attention']), ('awaiting_review', 'quiet'))
        self.assertEqual(supervisor.store.notices('project'), [])
        self.finish(replacement, ended_at='2026-11-09T17:00:02+00:00',
                    review_owner=self.owner)
        supervisor.tick()
        self.assertEqual(supervisor.store.runs('project')[0]['status'], 'complete')
        self.assertEqual(supervisor.store.notices('project')[0]['kind'], 'result')

    def test_review_revision_preserves_uncertain_notice_and_uses_new_notice(self):
        runtime = TeamRuntime(self.db)
        self.addCleanup(runtime.close)
        supervisor = self.supervisor(runtime)
        self.register(supervisor)
        self.finish(self.owner)
        self.finish(self.reviewer, outcome='failed', ended_at='2026-11-09T17:00:01+00:00')
        supervisor.tick()
        original = supervisor.store.claim_notice('project')
        supervisor.store.settle_notice('project', original['notice_id'], 'uncertain')
        replacement_id = str(uuid.uuid4())
        replacement = self.write_run(
            replacement_id, name='replacement-reviewer',
            mission=f'Independently review owner run {self.owner_id}.',
        )

        supervisor.revise_review({
            'owner_run_id': self.owner_id,
            'reviewer_run_id': replacement_id,
            'authority_ref': 'native:thread/turn-2',
        })

        self.assertEqual(supervisor.store.notices('project'), [])
        historical = runtime.connection.execute(
            'SELECT * FROM supervision_notice_history WHERE notice_id=?',
            (original['notice_id'],),
        ).fetchone()
        self.assertEqual(historical['status'], 'uncertain')
        self.finish(replacement, outcome='failed', ended_at='2026-11-09T17:00:02+00:00')
        supervisor.tick()
        current = supervisor.store.notices('project')[0]
        self.assertNotEqual(current['notice_id'], original['notice_id'])
        self.assertEqual(current['status'], 'pending')
        unchanged = runtime.connection.execute(
            'SELECT status FROM supervision_notice_history WHERE notice_id=?',
            (original['notice_id'],),
        ).fetchone()[0]
        self.assertEqual(unchanged, 'uncertain')

    def test_active_polling_reaches_more_than_one_batch(self):
        runtime = TeamRuntime(self.db)
        self.addCleanup(runtime.close)
        supervisor = self.supervisor(runtime)

        class Registry:
            @staticmethod
            def task(task_id):
                return {'id': task_id, 'revision': 1, 'objective': f'Observe {task_id}',
                        'status': 'running'}

        supervisor.command_registry = Registry()
        for index in range(21):
            owner_id = str(uuid.uuid4())
            reviewer_id = str(uuid.uuid4())
            self.write_run(owner_id, name=f'owner-{index}')
            self.write_run(reviewer_id, name=f'reviewer-{index}',
                           mission=f'Independently review owner run {owner_id}.')
            supervisor.register({
                'owner_run_id': owner_id,
                'reviewer_run_id': reviewer_id,
                'authority_ref': f'native:thread/turn-{index}',
                'linked_task_id': f'command-task-{index}',
            })

        supervisor.tick()
        supervisor.tick()

        observed = runtime.connection.execute(
            'SELECT count(*) FROM supervised_runs WHERE observed_at>0'
        ).fetchone()[0]
        self.assertEqual(observed, 21)

    def test_restart_makes_inflight_notice_uncertain_and_never_reclaims_it(self):
        runtime = TeamRuntime(self.db)
        supervisor = self.supervisor(runtime)
        self.register(supervisor)
        self.finish(self.owner)
        self.finish(self.reviewer, ended_at='2026-11-09T17:00:01+00:00',
                    review_owner=self.owner)
        supervisor.tick()
        claimed = supervisor.store.claim_notice('project')
        self.assertEqual(claimed['status'], 'delivering')
        runtime.close()

        reopened = TeamRuntime(self.db)
        self.addCleanup(reopened.close)
        store = SupervisionStore(reopened)
        self.assertEqual(store.notices('project')[0]['status'], 'uncertain')
        self.assertIsNone(store.claim_notice('project'))

    def test_concurrent_registration_and_notice_claim_have_one_owner(self):
        runtime = TeamRuntime(self.db)
        self.addCleanup(runtime.close)
        supervisor = self.supervisor(runtime)
        registrations = []
        threads = [threading.Thread(target=lambda: registrations.append(self.register(supervisor))) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len({item['task_id'] for item in registrations}), 1)
        self.finish(self.owner)
        self.finish(self.reviewer, ended_at='2026-11-09T17:00:01+00:00',
                    review_owner=self.owner)
        supervisor.tick()
        claims = []
        threads = [threading.Thread(target=lambda: claims.append(
            supervisor.store.claim_notice('project'))) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(item is not None for item in claims), 1)

    def test_background_service_continues_after_registration_client_exits(self):
        config = self.root / 'service.json'
        config.write_text(json.dumps({
            'db': str(self.db),
            'socket': str(self.read_socket),
            'scope': 'project',
            'poll_seconds': 0.05,
            'role_seconds': 60,
            'provider_timeout': 1,
            'sources': [{'kind': 'fixture'}],
            'supervision': self.supervision_config,
        }))
        process = multiprocessing.get_context('fork').Process(
            target=run_fixture_service, args=(str(config),)
        )
        process.start()
        self.addCleanup(lambda: process.kill() if process.is_alive() else None)
        wait_for(self.control_socket.exists)
        client = subprocess.run(
            [sys.executable, '-m', 'team_runtime', 'supervision', '--socket', str(self.control_socket),
             'register', '--owner-run', self.owner_id, '--reviewer-run', self.reviewer_id,
             '--authority-ref', 'native:thread/turn-1', '--linked-task', 'command-task-1'],
            cwd=Path(__file__).parent,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(client.returncode, 0, client.stderr)
        self.assertTrue(process.is_alive())

        self.finish(self.owner)
        self.finish(self.reviewer, ended_at='2026-11-09T17:00:01+00:00',
                    review_owner=self.owner)
        def status():
            result = subprocess.run(
                [sys.executable, '-m', 'team_runtime', 'supervision', '--socket',
                 str(self.control_socket), 'status'],
                cwd=Path(__file__).parent,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode:
                return None
            value = json.loads(result.stdout)
            return value if value['runs'] and value['runs'][0]['status'] == 'complete' else None
        completed = wait_for(status)
        self.assertEqual(len(completed['inbox']), 1)
        self.assertEqual(completed['inbox'][0]['kind'], 'result')
        self.assertTrue(process.is_alive())
        os.kill(process.pid, signal.SIGTERM)
        process.join(5)
        self.assertEqual(process.exitcode, 0)


if __name__ == '__main__':
    unittest.main()
