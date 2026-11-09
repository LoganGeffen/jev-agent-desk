from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
import socket
import stat
import subprocess
import threading
import time
import uuid
from typing import Any

from .models import AuthenticationRequired, ScopeDenied, UserPrincipal


TERMINAL_STATES = {'complete', 'blocked', 'failed', 'cancelled', 'failed_no_receipt'}
PROGRESS_STATES = {'queued', 'running', 'rollover_required'}
NOTICE_OUTCOMES = {'delivered', 'failed', 'uncertain'}
MAX_REQUEST_BYTES = 64 * 1024


class EvidenceRejected(ValueError):
    pass


def install_schema(connection) -> None:
    connection.executescript('''
        CREATE TABLE IF NOT EXISTS supervised_runs (
            supervision_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL UNIQUE,
            task_revision INTEGER NOT NULL,
            title TEXT NOT NULL,
            scope TEXT NOT NULL,
            run_id TEXT NOT NULL UNIQUE,
            run_dir TEXT NOT NULL,
            owner_task_sha256 TEXT NOT NULL,
            reviewer_run_id TEXT NOT NULL UNIQUE,
            reviewer_run_dir TEXT NOT NULL,
            reviewer_task_sha256 TEXT NOT NULL,
            authority_ref TEXT NOT NULL,
            authority_principal TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            owner_generation INTEGER NOT NULL,
            task_status TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'authorized','running','awaiting_review','blocked','review_failed','complete'
            )),
            attention TEXT NOT NULL CHECK (attention IN ('quiet','root_action','result_ready')),
            owner_state TEXT NOT NULL,
            reviewer_state TEXT NOT NULL,
            evidence_refs TEXT NOT NULL,
            revision INTEGER NOT NULL,
            observation_error TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            observed_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS supervision_notices (
            notice_id TEXT PRIMARY KEY,
            supervision_id TEXT NOT NULL,
            scope TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('blocker','result')),
            status TEXT NOT NULL CHECK (status IN ('pending','delivering','delivered','failed','uncertain')),
            summary TEXT NOT NULL,
            evidence_refs TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            UNIQUE (supervision_id, kind),
            FOREIGN KEY (supervision_id) REFERENCES supervised_runs(supervision_id)
        );
        CREATE TABLE IF NOT EXISTS supervision_notice_history (
            notice_id TEXT PRIMARY KEY,
            supervision_id TEXT NOT NULL,
            scope TEXT NOT NULL,
            kind TEXT NOT NULL,
            status TEXT NOT NULL,
            summary TEXT NOT NULL,
            evidence_refs TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            superseded_at REAL NOT NULL,
            FOREIGN KEY (supervision_id) REFERENCES supervised_runs(supervision_id)
        );
        CREATE INDEX IF NOT EXISTS supervised_runs_scope
            ON supervised_runs(scope, updated_at DESC);
        CREATE INDEX IF NOT EXISTS supervision_notices_inbox
            ON supervision_notices(scope, status, created_at);
    ''')
    columns = {row['name'] for row in connection.execute('PRAGMA table_info(supervised_runs)')}
    if 'observed_at' not in columns:
        connection.execute(
            'ALTER TABLE supervised_runs ADD COLUMN observed_at REAL NOT NULL DEFAULT 0'
        )


def recover(connection) -> int:
    now = time.time()
    cursor = connection.execute(
        """UPDATE supervision_notices
           SET status='uncertain',updated_at=?
           WHERE status='delivering'""",
        (now,),
    )
    return cursor.rowcount


def _text(value: Any, name: str, limit: int = 4096) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or '\x00' in value:
        raise ValueError(f'invalid {name}')
    return value


def _run_id(value: Any) -> str:
    value = _text(value, 'run ID', 64)
    try:
        parsed = uuid.UUID(value)
    except ValueError as error:
        raise ValueError('invalid run ID') from error
    if str(parsed) != value.lower():
        raise ValueError('invalid run ID')
    return value.lower()


def _timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise EvidenceRejected('receipt timestamp is invalid')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as error:
        raise EvidenceRejected('receipt timestamp is invalid') from error
    if parsed.tzinfo is None:
        raise EvidenceRejected('receipt timestamp is invalid')
    return parsed


def _read_json(path: Path, limit: int = 256 * 1024) -> tuple[dict[str, Any], str]:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError('run metadata identity rejected')
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('run metadata exceeds bound')
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError('run metadata is invalid') from error
    if not isinstance(value, dict):
        raise ValueError('run metadata must be an object')
    return value, hashlib.sha256(raw).hexdigest()


def read_run(run_root: Path, run_id: str) -> dict[str, Any]:
    run_id = _run_id(run_id)
    directory = run_root / run_id
    if not directory.is_dir() or directory.is_symlink() or directory.resolve().parent != run_root:
        raise ValueError('registered run directory is unavailable')
    task, task_digest = _read_json(directory / 'TASK.json')
    run, _ = _read_json(directory / 'RUN.json')
    status, _ = _read_json(directory / 'STATUS.json')
    if any(value.get('run_id') != run_id for value in (task, run, status)):
        raise EvidenceRejected('run metadata identity changed')
    mission = task.get('mission')
    if (not isinstance(mission, str) or
            task.get('mission_sha256') != hashlib.sha256(mission.encode()).hexdigest()):
        raise EvidenceRejected('run task digest is invalid')
    if Path(str(run.get('run_dir', ''))).resolve() != directory:
        raise EvidenceRejected('run directory binding changed')
    if not Path(str(run.get('cwd', ''))).is_absolute():
        raise EvidenceRejected('run working directory is invalid')
    return {
        'run_id': run_id,
        'directory': directory,
        'task': task,
        'task_sha256': task_digest,
        'run': run,
        'status': status,
    }


class AgentLeadValidator:
    def __init__(self, executable: str | Path, config: str | Path | None = None, timeout: float = 30):
        self.executable = str(Path(executable).resolve())
        self.config = str(Path(config).resolve()) if config else None
        self.timeout = timeout

    def validate(self, run: dict[str, Any]) -> tuple[dict[str, Any], str]:
        command = [self.executable]
        if self.config:
            command.extend(['--config', self.config])
        command.extend(['validate', run['run_id']])
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
        )
        try:
            validation = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise ValueError('agent-lead validation was unavailable') from error
        if (result.returncode != 0 or not isinstance(validation, dict) or
                validation.get('run_id') != run['run_id'] or validation.get('valid') is not True):
            raise EvidenceRejected('agent-lead rejected the run receipt')
        receipt, digest = _read_json(run['directory'] / 'RECEIPT.json')
        if receipt.get('run_id') != run['run_id'] or receipt.get('receipt_validated') is not True:
            raise EvidenceRejected('validated receipt identity changed')
        return receipt, digest


class CommandRegistryReader:
    def __init__(self, executable: str | Path, config: str | Path, timeout: float = 5):
        self.executable = str(Path(executable).resolve())
        self.config = str(Path(config).resolve())
        self.timeout = timeout

    def task(self, task_id: str) -> dict[str, Any]:
        result = subprocess.run(
            [self.executable, '--config', self.config, 'state'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
        )
        try:
            state = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise ValueError('command registry is unavailable') from error
        if (result.returncode != 0 or not isinstance(state, dict) or state.get('ok') is False or
                not isinstance(state.get('tasks'), list)):
            raise ValueError('command registry is unavailable')
        matches = [item for item in state['tasks'] if isinstance(item, dict) and item.get('id') == task_id]
        if len(matches) != 1:
            raise ValueError('linked command task is unavailable')
        task = matches[0]
        if (task.get('status') in {'done', 'cancelled'} or
                not isinstance(task.get('revision'), int) or
                not isinstance(task.get('objective'), str)):
            raise ValueError('linked command task is not open')
        return task


class SupervisionStore:
    def __init__(self, runtime):
        self.runtime = runtime

    @staticmethod
    def _decode(row) -> dict[str, Any]:
        value = dict(row)
        value['evidence_refs'] = json.loads(value['evidence_refs'])
        return value

    def register(
        self,
        principal: UserPrincipal,
        owner: dict[str, Any],
        reviewer: dict[str, Any],
        authority_ref: str,
        linked_task: dict[str, Any],
    ) -> dict[str, Any]:
        if not isinstance(principal, UserPrincipal) or principal.authenticated is not True:
            raise AuthenticationRequired('authenticated user required')
        scope = next(iter(principal.scopes)) if len(principal.scopes) == 1 else None
        if scope is None:
            raise ScopeDenied('supervisor requires one fixed scope')
        authority_ref = _text(authority_ref, 'authority reference')
        task_id = _text(linked_task.get('id'), 'linked task ID', 200)
        task_revision = linked_task.get('revision')
        if isinstance(task_revision, bool) or not isinstance(task_revision, int) or task_revision < 1:
            raise ValueError('linked task revision is invalid')
        title = _text(linked_task.get('objective'), 'linked task objective', 1000)
        owner_id = owner['run_id']
        reviewer_id = reviewer['run_id']
        if owner_id == reviewer_id:
            raise ValueError('owner and reviewer runs must be distinct')
        reviewer_contract = reviewer['task'].get('mission', '') + '\n' + '\n'.join(
            item for item in reviewer['task'].get('acceptance_criteria', []) if isinstance(item, str)
        )
        if owner_id not in reviewer_contract:
            raise ValueError('reviewer task is not bound to the owner run')
        now = time.time()
        expected = {
            'run_dir': str(owner['directory']),
            'owner_task_sha256': owner['task_sha256'],
            'reviewer_run_id': reviewer_id,
            'reviewer_run_dir': str(reviewer['directory']),
            'reviewer_task_sha256': reviewer['task_sha256'],
            'authority_ref': authority_ref,
            'authority_principal': principal.principal_id,
            'task_id': task_id,
            'task_revision': task_revision,
        }
        with self.runtime.lock, self.runtime._transaction() as connection:
            existing = connection.execute(
                'SELECT * FROM supervised_runs WHERE run_id=?', (owner_id,)
            ).fetchone()
            if existing:
                actual = dict(existing)
                if actual['scope'] != scope or any(actual[key] != value for key, value in expected.items()):
                    raise ValueError('run already has a different supervision registration')
                return self._decode(existing)
            conflict = connection.execute(
                '''SELECT 1 FROM supervised_runs
                   WHERE task_id=? OR reviewer_run_id=? LIMIT 1''',
                (task_id, reviewer_id),
            ).fetchone()
            if conflict:
                raise ValueError('task or reviewer already has a supervision owner')
            supervision_id = f'supervision_{uuid.uuid4().hex}'
            connection.execute(
                '''INSERT INTO supervised_runs
                   (supervision_id,task_id,task_revision,title,scope,run_id,run_dir,owner_task_sha256,
                    reviewer_run_id,reviewer_run_dir,reviewer_task_sha256,authority_ref,
                    authority_principal,owner_id,owner_generation,task_status,status,attention,owner_state,
                    reviewer_state,evidence_refs,revision,observation_error,created_at,updated_at,observed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,'running','authorized','quiet',?,?,'[]',1,NULL,?,?,0)''',
                (supervision_id, task_id, task_revision, title, scope, owner_id, str(owner['directory']),
                 owner['task_sha256'], reviewer_id, str(reviewer['directory']), reviewer['task_sha256'],
                 authority_ref, principal.principal_id, f'agent-lead:{owner_id}',
                 owner['status']['state'], reviewer['status']['state'], now, now),
            )
            row = connection.execute(
                'SELECT * FROM supervised_runs WHERE supervision_id=?', (supervision_id,)
            ).fetchone()
        return self._decode(row)

    def runs(self, scope: str, *, active_only: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        clause = " AND s.status NOT IN ('blocked','review_failed','complete')" if active_only else ''
        order = 's.observed_at,s.created_at' if active_only else 's.updated_at DESC'
        with self.runtime.lock:
            rows = self.runtime.connection.execute(
                f'''SELECT s.*
                    FROM supervised_runs s WHERE s.scope=?{clause} ORDER BY {order} LIMIT ?''',
                (scope, limit),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def run(self, scope: str, run_id: str) -> dict[str, Any] | None:
        with self.runtime.lock:
            row = self.runtime.connection.execute(
                'SELECT * FROM supervised_runs WHERE scope=? AND run_id=?', (scope, run_id)
            ).fetchone()
        return self._decode(row) if row is not None else None

    def mark_observed(self, supervision_id: str) -> None:
        with self.runtime.lock, self.runtime._transaction() as connection:
            connection.execute(
                'UPDATE supervised_runs SET observed_at=? WHERE supervision_id=?',
                (time.time(), supervision_id),
            )

    def revise_review(
        self,
        principal: UserPrincipal,
        owner: dict[str, Any],
        reviewer: dict[str, Any],
        authority_ref: str,
        linked_task: dict[str, Any],
    ) -> dict[str, Any]:
        if not isinstance(principal, UserPrincipal) or principal.authenticated is not True:
            raise AuthenticationRequired('authenticated user required')
        scope = next(iter(principal.scopes)) if len(principal.scopes) == 1 else None
        if scope is None:
            raise ScopeDenied('supervisor requires one fixed scope')
        authority_ref = _text(authority_ref, 'authority reference')
        reviewer_id = reviewer['run_id']
        owner_id = owner['run_id']
        if reviewer_id == owner_id:
            raise ValueError('owner and reviewer runs must be distinct')
        reviewer_contract = reviewer['task'].get('mission', '') + '\n' + '\n'.join(
            item for item in reviewer['task'].get('acceptance_criteria', []) if isinstance(item, str)
        )
        if owner_id not in reviewer_contract:
            raise ValueError('reviewer task is not bound to the owner run')
        now = time.time()
        with self.runtime.lock, self.runtime._transaction() as connection:
            row = connection.execute(
                'SELECT * FROM supervised_runs WHERE run_id=? AND scope=?', (owner_id, scope)
            ).fetchone()
            if row is None:
                raise KeyError(owner_id)
            if row['status'] != 'review_failed':
                raise ValueError('review replacement requires a failed review')
            if row['owner_task_sha256'] != owner['task_sha256']:
                raise EvidenceRejected('registered owner task metadata changed')
            if linked_task.get('id') != row['task_id']:
                raise ValueError('linked command task changed')
            conflict = connection.execute(
                'SELECT 1 FROM supervised_runs WHERE reviewer_run_id=? LIMIT 1', (reviewer_id,)
            ).fetchone()
            if conflict:
                raise ValueError('reviewer already has a supervision owner')
            connection.execute(
                '''UPDATE supervised_runs SET task_revision=?,title=?,reviewer_run_id=?,reviewer_run_dir=?,
                   reviewer_task_sha256=?,authority_ref=?,authority_principal=?,task_status='review',
                   status='awaiting_review',attention='quiet',reviewer_state=?,revision=revision+1,
                   observation_error=NULL,updated_at=?,observed_at=0 WHERE supervision_id=?''',
                (linked_task['revision'], linked_task['objective'], reviewer_id,
                 str(reviewer['directory']), reviewer['task_sha256'], authority_ref,
                 principal.principal_id, reviewer['status']['state'], now, row['supervision_id']),
            )
            connection.execute(
                '''INSERT INTO supervision_notice_history
                   (notice_id,supervision_id,scope,kind,status,summary,evidence_refs,
                    created_at,updated_at,superseded_at)
                   SELECT notice_id,supervision_id,scope,kind,status,summary,evidence_refs,
                          created_at,updated_at,?
                   FROM supervision_notices WHERE supervision_id=? AND kind='blocker' ''',
                (now, row['supervision_id']),
            )
            connection.execute(
                "DELETE FROM supervision_notices WHERE supervision_id=? AND kind='blocker'",
                (row['supervision_id'],),
            )
            updated = connection.execute(
                'SELECT * FROM supervised_runs WHERE supervision_id=?', (row['supervision_id'],)
            ).fetchone()
        return self._decode(updated)

    def transition(
        self,
        supervision_id: str,
        *,
        status: str,
        attention: str,
        task_status: str,
        owner_state: str,
        reviewer_state: str,
        evidence_refs: list[str] | None = None,
        observation_error: str | None = None,
        notice_kind: str | None = None,
        notice_summary: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self.runtime.lock, self.runtime._transaction() as connection:
            row = connection.execute(
                'SELECT * FROM supervised_runs WHERE supervision_id=?', (supervision_id,)
            ).fetchone()
            if row is None:
                raise KeyError(supervision_id)
            if row['status'] in {'blocked', 'review_failed', 'complete'}:
                return self._decode(row)
            refs = evidence_refs if evidence_refs is not None else json.loads(row['evidence_refs'])
            encoded_refs = json.dumps(refs)
            if (notice_kind is None and row['status'] == status and row['attention'] == attention and
                    row['task_status'] == task_status and row['owner_state'] == owner_state and
                    row['reviewer_state'] == reviewer_state and row['evidence_refs'] == encoded_refs and
                    row['observation_error'] == observation_error):
                return self._decode(row)
            connection.execute(
                '''UPDATE supervised_runs SET status=?,attention=?,task_status=?,owner_state=?,reviewer_state=?,
                   evidence_refs=?,revision=revision+1,observation_error=?,updated_at=?
                   WHERE supervision_id=?''',
                (status, attention, task_status, owner_state, reviewer_state, encoded_refs,
                 observation_error, now, supervision_id),
            )
            if notice_kind:
                summary = _text(notice_summary, 'notice summary', 1200)
                connection.execute(
                    '''INSERT INTO supervision_notices
                       (notice_id,supervision_id,scope,kind,status,summary,evidence_refs,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(supervision_id,kind) DO NOTHING''',
                    (f'notice_{uuid.uuid4().hex}', supervision_id, row['scope'], notice_kind,
                     'pending', summary, json.dumps(refs), now, now),
                )
            updated = connection.execute(
                'SELECT * FROM supervised_runs WHERE supervision_id=?', (supervision_id,)
            ).fetchone()
        return self._decode(updated)

    def notices(self, scope: str, *, include_delivered: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        clause = '' if include_delivered else " AND status!='delivered'"
        with self.runtime.lock:
            rows = self.runtime.connection.execute(
                f'''SELECT * FROM supervision_notices WHERE scope=?{clause}
                    ORDER BY created_at LIMIT ?''',
                (scope, limit),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def claim_notice(self, scope: str) -> dict[str, Any] | None:
        now = time.time()
        with self.runtime.lock, self.runtime._transaction() as connection:
            row = connection.execute(
                """SELECT * FROM supervision_notices
                   WHERE scope=? AND status='pending' ORDER BY created_at LIMIT 1""",
                (scope,),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE supervision_notices SET status='delivering',updated_at=? WHERE notice_id=?",
                (now, row['notice_id']),
            )
            updated = connection.execute(
                'SELECT * FROM supervision_notices WHERE notice_id=?', (row['notice_id'],)
            ).fetchone()
        return self._decode(updated)

    def settle_notice(self, scope: str, notice_id: str, outcome: str) -> dict[str, Any]:
        if outcome not in NOTICE_OUTCOMES:
            raise ValueError('invalid notice outcome')
        notice_id = _text(notice_id, 'notice ID', 200)
        now = time.time()
        with self.runtime.lock, self.runtime._transaction() as connection:
            row = connection.execute(
                'SELECT * FROM supervision_notices WHERE notice_id=? AND scope=?', (notice_id, scope)
            ).fetchone()
            if row is None:
                raise KeyError(notice_id)
            if row['status'] == outcome:
                return self._decode(row)
            if row['status'] != 'delivering':
                raise ValueError('notice is not in delivery')
            connection.execute(
                'UPDATE supervision_notices SET status=?,updated_at=? WHERE notice_id=?',
                (outcome, now, notice_id),
            )
            updated = connection.execute(
                'SELECT * FROM supervision_notices WHERE notice_id=?', (notice_id,)
            ).fetchone()
        return self._decode(updated)


class BackgroundSupervisor:
    def __init__(self, runtime, config: dict[str, Any], scope: str, validator=None, command_registry=None):
        self.runtime = runtime
        self.scope = scope
        self.run_root = Path(config['run_root']).resolve()
        self.poll_seconds = float(config['poll_seconds'])
        if not self.run_root.is_dir():
            raise ValueError('agent run root is unavailable')
        self.principal = UserPrincipal(config['principal_id'], True, frozenset({scope}))
        self.validator = validator or AgentLeadValidator(
            config['agent_lead'], config.get('agent_lead_config')
        )
        self.command_registry = command_registry or CommandRegistryReader(
            config['command_cli'], config['command_config']
        )
        self.store = SupervisionStore(runtime)
        self.control = SupervisionControl(self, config['socket'])

    def start(self) -> None:
        self.control.start()

    def stop(self) -> None:
        self.control.stop()

    def register(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if set(arguments) != {'owner_run_id', 'reviewer_run_id', 'authority_ref', 'linked_task_id'}:
            raise ValueError('invalid registration fields')
        owner = read_run(self.run_root, arguments['owner_run_id'])
        reviewer = read_run(self.run_root, arguments['reviewer_run_id'])
        linked_task = self.command_registry.task(arguments['linked_task_id'])
        return self.store.register(
            self.principal, owner, reviewer, arguments['authority_ref'], linked_task
        )

    def revise_review(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if set(arguments) != {'owner_run_id', 'reviewer_run_id', 'authority_ref'}:
            raise ValueError('invalid review revision fields')
        owner = read_run(self.run_root, arguments['owner_run_id'])
        reviewer = read_run(self.run_root, arguments['reviewer_run_id'])
        existing = self.store.run(self.scope, owner['run_id'])
        if existing is None:
            raise KeyError(owner['run_id'])
        linked_task = self.command_registry.task(existing['task_id'])
        return self.store.revise_review(
            self.principal, owner, reviewer, arguments['authority_ref'], linked_task
        )

    def tick(self) -> None:
        for item in self.store.runs(self.scope, active_only=True):
            try:
                self._observe(item)
            except EvidenceRejected as error:
                self.store.transition(
                    item['supervision_id'], status='blocked', attention='root_action',
                    task_status='blocked', owner_state=item['owner_state'],
                    reviewer_state=item['reviewer_state'], observation_error=type(error).__name__,
                    notice_kind='blocker',
                    notice_summary=f"Supervision for {item['run_id']} needs root attention; run evidence could not be verified.",
                )
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                self.store.transition(
                    item['supervision_id'], status=item['status'], attention='quiet',
                    task_status=item['task_status'], owner_state=item['owner_state'],
                    reviewer_state=item['reviewer_state'], observation_error=type(error).__name__,
                )
            finally:
                self.store.mark_observed(item['supervision_id'])

    def _observe(self, item: dict[str, Any]) -> None:
        owner = read_run(self.run_root, item['run_id'])
        reviewer = read_run(self.run_root, item['reviewer_run_id'])
        if (owner['task_sha256'] != item['owner_task_sha256'] or
                reviewer['task_sha256'] != item['reviewer_task_sha256']):
            raise ValueError('registered task metadata changed')
        owner_state = owner['status'].get('state')
        reviewer_state = reviewer['status'].get('state')
        if owner_state in PROGRESS_STATES:
            self.store.transition(
                item['supervision_id'], status='running', attention='quiet', task_status='running',
                owner_state=owner_state, reviewer_state=reviewer_state,
            )
            return
        if owner_state not in TERMINAL_STATES:
            raise EvidenceRejected('owner state is unsupported')
        owner_receipt, owner_digest = self.validator.validate(owner)
        owner_ref = f"agent-lead:{owner['run_id']}:receipt:{owner_digest}"
        if owner_receipt.get('outcome') != 'complete':
            self.store.transition(
                item['supervision_id'], status='blocked', attention='root_action', task_status='blocked',
                owner_state=owner_state, reviewer_state=reviewer_state, evidence_refs=[owner_ref],
                notice_kind='blocker',
                notice_summary=f"Delegated owner {owner['run_id']} ended {owner_receipt.get('outcome')}; root action is required.",
            )
            return
        if reviewer_state in PROGRESS_STATES:
            self.store.transition(
                item['supervision_id'], status='awaiting_review', attention='quiet', task_status='review',
                owner_state=owner_state, reviewer_state=reviewer_state, evidence_refs=[owner_ref],
            )
            return
        if reviewer_state not in TERMINAL_STATES:
            raise EvidenceRejected('reviewer state is unsupported')
        reviewer_receipt, reviewer_digest = self.validator.validate(reviewer)
        reviewer_ref = f"agent-lead:{reviewer['run_id']}:receipt:{reviewer_digest}"
        refs = [owner_ref, reviewer_ref]
        if reviewer_receipt.get('outcome') != 'complete':
            self.store.transition(
                item['supervision_id'], status='review_failed', attention='root_action', task_status='blocked',
                owner_state=owner_state, reviewer_state=reviewer_state, evidence_refs=refs,
                notice_kind='blocker',
                notice_summary=f"Independent review for {owner['run_id']} did not pass; completion remains unverified.",
            )
            return
        review_check = f"review:{owner['run_id']}:receipt:{owner_digest}"
        verdicts = [
            check for check in reviewer_receipt.get('checks', [])
            if isinstance(check, dict) and check.get('name') == review_check
        ]
        if len(verdicts) != 1 or verdicts[0].get('status') != 'pass':
            self.store.transition(
                item['supervision_id'], status='review_failed', attention='root_action',
                task_status='blocked', owner_state=owner_state, reviewer_state=reviewer_state,
                evidence_refs=refs, notice_kind='blocker',
                notice_summary=f"Independent review for {owner['run_id']} did not provide a receipt-bound pass verdict; completion remains unverified.",
            )
            return
        if _timestamp(reviewer_receipt.get('ended_at')) < _timestamp(owner_receipt.get('ended_at')):
            raise EvidenceRejected('review ended before owner result')
        summary = _text(owner_receipt.get('summary'), 'owner summary', 900)
        self.store.transition(
            item['supervision_id'], status='complete', attention='result_ready', task_status='complete',
            owner_state=owner_state, reviewer_state=reviewer_state, evidence_refs=refs,
            notice_kind='result',
            notice_summary=f'{summary} Independent review passed.',
        )


class SupervisionControl:
    def __init__(self, supervisor: BackgroundSupervisor, path: str | Path):
        self.supervisor = supervisor
        self.path = Path(path).resolve()
        self._stop = threading.Event()
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._identity: tuple[int, int] | None = None

    def start(self) -> None:
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if stat.S_IMODE(self.path.parent.stat().st_mode) & 0o077:
            raise PermissionError(f'socket directory is not private: {self.path.parent}')
        if self.path.exists() or self.path.is_symlink():
            if not stat.S_ISSOCK(self.path.lstat().st_mode):
                raise FileExistsError(self.path)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.2)
                try:
                    probe.connect(str(self.path))
                except OSError:
                    pass
                else:
                    raise RuntimeError(f'socket already has an active service: {self.path}')
            self.path.unlink()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        previous_umask = os.umask(0o177)
        try:
            listener.bind(str(self.path))
        finally:
            os.umask(previous_umask)
        os.chmod(self.path, 0o600)
        info = self.path.lstat()
        self._identity = (info.st_dev, info.st_ino)
        listener.listen()
        listener.settimeout(0.2)
        self._listener = listener
        self._thread = threading.Thread(target=self._serve, name='supervision-control', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._listener is not None:
            self._listener.close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return
        if self._identity == (info.st_dev, info.st_ino):
            self.path.unlink()

    def _serve(self) -> None:
        assert self._listener is not None
        while not self._stop.is_set():
            try:
                connection, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                if self._stop.is_set():
                    return
                raise
            with connection:
                connection.settimeout(5)
                response = self._handle(connection)
                try:
                    connection.sendall(json.dumps(response, ensure_ascii=False).encode() + b'\n')
                except OSError:
                    pass

    def _handle(self, connection: socket.socket) -> dict[str, Any]:
        request = bytearray()
        try:
            while b'\n' not in request:
                block = connection.recv(min(65536, MAX_REQUEST_BYTES + 1 - len(request)))
                if not block:
                    raise ValueError
                request.extend(block)
                if len(request) > MAX_REQUEST_BYTES:
                    raise ValueError
            line, trailing = bytes(request).split(b'\n', 1)
            if trailing or not line:
                raise ValueError
            payload = json.loads(line)
            if not isinstance(payload, dict) or set(payload) != {'action', 'arguments'}:
                raise ValueError
            action = payload['action']
            arguments = payload['arguments']
            if not isinstance(arguments, dict):
                raise ValueError
            if action == 'register':
                result = self.supervisor.register(arguments)
            elif action == 'revise-review':
                result = self.supervisor.revise_review(arguments)
            elif action == 'status' and not arguments:
                result = {
                    'runs': self.supervisor.store.runs(self.supervisor.scope),
                    'inbox': self.supervisor.store.notices(self.supervisor.scope),
                }
            elif action == 'inbox' and not arguments:
                result = self.supervisor.store.notices(self.supervisor.scope)
            elif action == 'claim' and not arguments:
                result = self.supervisor.store.claim_notice(self.supervisor.scope)
            elif action == 'settle' and set(arguments) == {'notice_id', 'outcome'}:
                result = self.supervisor.store.settle_notice(
                    self.supervisor.scope, arguments['notice_id'], arguments['outcome']
                )
            else:
                raise ValueError
            return {'result': result}
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError,
                subprocess.SubprocessError) as error:
            return {'error': type(error).__name__}


def request(path: str | Path, action: str, arguments: dict[str, Any], timeout: float = 5) -> Any:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(Path(path).resolve()))
        client.sendall(json.dumps({'action': action, 'arguments': arguments}).encode() + b'\n')
        response = bytearray()
        while b'\n' not in response:
            block = client.recv(65536)
            if not block:
                raise RuntimeError('supervision service closed without a response')
            response.extend(block)
    value = json.loads(bytes(response).split(b'\n', 1)[0])
    if 'error' in value:
        raise RuntimeError(value['error'])
    return value['result']


def context_projection(connection, scope: str) -> dict[str, Any]:
    runs = connection.execute(
        '''SELECT s.rowid AS record_id,s.*
           FROM supervised_runs s
           WHERE s.scope=? ORDER BY s.updated_at DESC LIMIT 9''',
        (scope,),
    ).fetchall()
    notices = connection.execute(
        '''SELECT rowid AS record_id,* FROM supervision_notices
           WHERE scope=? AND status!='delivered' ORDER BY created_at LIMIT 9''',
        (scope,),
    ).fetchall()
    run_total = connection.execute(
        'SELECT count(*) FROM supervised_runs WHERE scope=?', (scope,)
    ).fetchone()[0]
    notice_total = connection.execute(
        "SELECT count(*) FROM supervision_notices WHERE scope=? AND status!='delivered'", (scope,)
    ).fetchone()[0]
    def decode(rows):
        return [SupervisionStore._decode(row) for row in rows[:8]]
    return {
        'supervised_runs': decode(runs),
        'result_inbox': decode(notices),
        'context_window': {
            'supervised_runs': {'total_matching': run_total, 'included': min(8, len(runs)),
                                'next_before': runs[7]['record_id'] if len(runs) > 8 else None,
                                'content_omitted': run_total > 8},
            'result_inbox': {'total_matching': notice_total, 'included': min(8, len(notices)),
                             'next_before': notices[7]['record_id'] if len(notices) > 8 else None,
                             'content_omitted': notice_total > 8},
        },
    }
