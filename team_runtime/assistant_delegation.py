"""Host-authorized bounded delegation to agent-lead runs over TeamRuntime records.

Launch is an effectful TeamRuntime tool: the assignment row and the effect attempt (operation ID) are durable before
agent-lead runs, a crash or unparseable launch is ``uncertain`` and is never retried, and an unresolved attempt fences
the worktree target.  Lifecycle comes only from agent-lead run records and validated receipts; reviewed completion is
read from the existing ``supervised_runs`` registration rather than a second review contract.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .models import (EffectConflict, Fenced, Finding, GrantDenied, Hole, RoleResult, TeamRuntimeError, ToolResult,
                     UserPrincipal)
from .runtime import TeamRuntime
from .memory import native_voice_wrapper
from .supervision import (PROGRESS_STATES, TERMINAL_STATES, AgentLeadValidator, EvidenceRejected, SupervisionStore,
                          _read_json, read_run)

ROLE = 'delegation'
TOOL_NAME = 'agent_lead_start'
TOOL_VERSION = '1'
HEAVYWEIGHT_CAP = 2
AGENTS = {'claude', 'codex', 'agy'}
NOTICE_OUTCOMES = {'submitted', 'failed', 'uncertain'}
# States that may hold a live heavyweight process (or might, when the launch is uncertain).
CAP_STATES = {'authorized', 'launching', 'launch_uncertain', 'running', 'evidence_rejected'}
OPEN_STATES = CAP_STATES | {'awaiting_review'}
REASSIGNABLE = {'not_started', 'launch_failed', 'owner_complete', 'reviewed_complete', 'review_failed', 'blocked'}
STATUSES = OPEN_STATES | REASSIGNABLE
# agent-lead engine_command runs `claude -p`, `codex exec` and `agy --print`: non-interactive processes in tmux.
PROVIDER_SURFACE = {
    'claude': 'claude -p (non-interactive print process)',
    'codex': 'codex exec (non-interactive exec process)',
    'agy': 'agy --print (non-interactive print process)',
}
LABEL = re.compile(r'[a-z0-9][a-z0-9_.-]{0,47}')


class DelegationRefused(TeamRuntimeError):
    def __init__(self, code: str, detail: str):
        super().__init__(f'{code}: {detail}')
        self.code = code
        self.detail = detail


class RequestConflict(TeamRuntimeError):
    pass


class LaunchUncertain(RuntimeError):
    pass


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _sha(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _text(value: Any, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or '\x00' in value:
        raise ValueError(f'invalid {name}')
    return value


def _clip(value: Any, limit: int = 600) -> str:
    text = str(value or '')
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _marker(operation_id: str) -> str:
    return f'(operation {operation_id})'


def install_schema(connection) -> None:
    states = ','.join(f"'{state}'" for state in sorted(STATUSES))
    connection.executescript(f'''
        CREATE TABLE IF NOT EXISTS delegation_assignments (
            assignment_id TEXT PRIMARY KEY,
            operation_id TEXT NOT NULL UNIQUE,
            request_sha256 TEXT NOT NULL,
            scope TEXT NOT NULL,
            label TEXT NOT NULL,
            principal_id TEXT NOT NULL,
            intent_id TEXT NOT NULL,
            intent_mandate_revision INTEGER NOT NULL,
            basis_mandate_revision INTEGER NOT NULL,
            orchestration_root TEXT NOT NULL,
            worktree TEXT NOT NULL,
            agent TEXT NOT NULL,
            model TEXT,
            effort TEXT,
            mission TEXT NOT NULL,
            acceptance TEXT NOT NULL,
            review_required INTEGER NOT NULL,
            launched_by TEXT NOT NULL CHECK (launched_by IN ('coordinator','preexisting')),
            task_id TEXT,
            target_id TEXT,
            target_generation INTEGER,
            owner_id TEXT,
            owner_generation INTEGER,
            status TEXT NOT NULL CHECK (status IN ({states})),
            status_reason TEXT,
            run_id TEXT UNIQUE,
            binding TEXT,
            owner_state TEXT,
            evidence_refs TEXT NOT NULL,
            result_summary TEXT,
            result_commit_id TEXT,
            result_commit_status TEXT,
            supersedes TEXT,
            superseded_by TEXT,
            observation_error TEXT,
            revision INTEGER NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            lifecycle_at REAL NOT NULL,
            observed_at REAL NOT NULL,
            FOREIGN KEY (task_id) REFERENCES tasks(task_id),
            FOREIGN KEY (intent_id) REFERENCES user_intents(intent_id)
        );
        CREATE INDEX IF NOT EXISTS delegation_assignments_scope
            ON delegation_assignments(scope, label, created_at);
        CREATE TABLE IF NOT EXISTS delegation_notices (
            notice_id TEXT PRIMARY KEY,
            assignment_id TEXT NOT NULL,
            scope TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('blocker','result')),
            status TEXT NOT NULL CHECK (status IN ('pending','delivering','submitted','failed','uncertain')),
            summary TEXT NOT NULL,
            evidence_refs TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            UNIQUE (assignment_id, kind),
            FOREIGN KEY (assignment_id) REFERENCES delegation_assignments(assignment_id)
        );
    ''')


def git_worktree(path: str) -> dict[str, Any]:
    """Return the git identity of ``path``; ``linked`` is true only for a secondary worktree."""
    result = subprocess.run(
        ['git', '-C', path, 'rev-parse', '--path-format=absolute', '--show-toplevel', '--git-dir',
         '--git-common-dir'],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=False,
    )
    lines = result.stdout.splitlines()
    if result.returncode != 0 or len(lines) != 3:
        return {'toplevel': None, 'linked': False}
    toplevel, git_dir, common = (str(Path(line).resolve()) for line in lines)
    return {'toplevel': toplevel, 'linked': git_dir != common}


class AgentLeadRunner:
    """Launches through the established ``agent-lead start`` command and returns its emitted run record."""

    def __init__(self, executable: str | Path, config: str | Path | None = None, timeout: float = 60):
        self.executable = str(Path(executable).resolve())
        self.config = str(Path(config).resolve()) if config else None
        self.timeout = timeout

    def start(self, request: Mapping[str, Any]) -> dict[str, Any]:
        command = [self.executable] + (['--config', self.config] if self.config else []) + [
            'start', '--agent', request['agent'], '--name', request['name'], '--cwd', request['cwd'],
            '--task', request['mission'], '--orchestration-root', request['orchestration_root'],
        ]
        for item in request['acceptance_criteria']:
            command += ['--accept', item]
        for option in ('model', 'effort', 'tmux_session'):
            if request.get(option):
                command += ['--' + option.replace('_', '-'), request[option]]
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=self.timeout, check=False)
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise LaunchUncertain('agent-lead start emitted no run record') from error
        if not isinstance(value, dict):
            raise LaunchUncertain('agent-lead start emitted no run record')
        return value


class AgentLeadStartTool:
    """TeamRuntime effectful tool: invoked only through ``execute_tool`` with a live grant and exact target."""
    name = TOOL_NAME
    version = TOOL_VERSION
    effectful = True

    def __init__(self, runner):
        self.runner = runner

    def invoke(self, arguments: Mapping[str, Any], *, target: Mapping[str, Any] | None) -> ToolResult:
        identity = json.loads(target['exact_identity']) if target else {}
        if (identity.get('worktree') != arguments['cwd'] or
                identity.get('orchestration_root') != arguments['orchestration_root']):
            raise Fenced('launch target does not match the requested worktree')
        run = self.runner.start(arguments)
        run_id = run.get('run_id')
        if not isinstance(run_id, str) or not run_id:
            raise LaunchUncertain('agent-lead start returned no run identity')
        state = (run.get('status') or {}).get('state')
        output = {
            'run_id': run_id, 'run_dir': run.get('run_dir'), 'state': state, 'agent': run.get('agent'),
            'cwd': run.get('cwd'), 'orchestration_root': run.get('orchestration_root'),
        }
        if state == 'failed_no_receipt':
            return ToolResult('known_failure', output, (f'agent-lead:{run_id}:status',))
        return ToolResult('verified_success', output, (f'agent-lead:{run_id}:run',))


class DelegationCoordinator:
    def __init__(
        self,
        runtime: TeamRuntime,
        *,
        run_root: str | Path,
        orchestration_root: str,
        runner=None,
        validator=None,
        agent_lead: str | Path | None = None,
        agent_lead_config: str | Path | None = None,
        worktree_probe: Callable[[str], Mapping[str, Any]] = git_worktree,
        max_heavyweight: int = HEAVYWEIGHT_CAP,
        clock: Callable[[], float] = time.time,
    ):
        parsed = uuid.UUID(orchestration_root)
        if parsed.version != 4 or str(parsed) != orchestration_root:
            raise ValueError('orchestration root must be a canonical UUIDv4')
        if not 1 <= max_heavyweight <= HEAVYWEIGHT_CAP:
            raise ValueError(f'heavyweight lead cap is at most {HEAVYWEIGHT_CAP}')
        self.runtime = runtime
        self.run_root = Path(run_root).resolve()
        if not self.run_root.is_dir():
            raise ValueError('agent run root is unavailable')
        self.orchestration_root = orchestration_root
        if runner is None or validator is None:
            if agent_lead is None:
                raise ValueError('agent-lead executable is required without injected runner and validator')
        self.runner = runner or AgentLeadRunner(agent_lead, agent_lead_config)
        self.validator = validator or AgentLeadValidator(agent_lead, agent_lead_config)
        self.worktree_probe = worktree_probe
        self.max_heavyweight = max_heavyweight
        self.clock = clock
        self.supervision = SupervisionStore(runtime)
        self._lock = threading.Lock()
        existing = runtime.tools.get(TOOL_NAME)
        if existing is not None and not isinstance(existing, AgentLeadStartTool):
            raise ValueError(f'{TOOL_NAME} is already registered by another tool')
        runtime.tools[TOOL_NAME] = AgentLeadStartTool(self.runner)
        with runtime.lock, runtime._transaction() as connection:
            install_schema(connection)
        self.recovered = self.recover()

    # ----------------------------------------------------------------- records
    def _row(self, query: str, args: Sequence[Any] = ()) -> dict[str, Any] | None:
        with self.runtime.lock:
            row = self.runtime.connection.execute(query, args).fetchone()
        return dict(row) if row is not None else None

    def _rows(self, query: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self.runtime.lock:
            return [dict(row) for row in self.runtime.connection.execute(query, args).fetchall()]

    @staticmethod
    def _decode(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        value = dict(row)
        value['acceptance'] = json.loads(value['acceptance'])
        value['evidence_refs'] = json.loads(value['evidence_refs'])
        value['binding'] = json.loads(value['binding']) if value['binding'] else None
        value['review_required'] = bool(value['review_required'])
        return value

    def assignment(self, assignment_id: str) -> dict[str, Any]:
        row = self._row('SELECT * FROM delegation_assignments WHERE assignment_id=?', (assignment_id,))
        if row is None:
            raise KeyError(assignment_id)
        return self._decode(row)

    def assignments(self, scope: str, *, open_only: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        clause = f" AND status IN ({','.join('?' * len(OPEN_STATES))})" if open_only else ''
        args = [scope, *sorted(OPEN_STATES)] if open_only else [scope]
        rows = self._rows(f'SELECT * FROM delegation_assignments WHERE scope=?{clause} '
                          'ORDER BY created_at DESC LIMIT ?', (*args, limit))
        return [self._decode(row) for row in rows]

    def _update(self, assignment_id: str, *, lifecycle: bool = False, notice: tuple[str, str] | None = None,
                **fields: Any) -> dict[str, Any]:
        now = self.clock()
        for key in ('binding', 'evidence_refs'):
            if key in fields and not isinstance(fields[key], str) and fields[key] is not None:
                fields[key] = _json(fields[key])
        with self.runtime.lock, self.runtime._transaction() as connection:
            row = connection.execute('SELECT * FROM delegation_assignments WHERE assignment_id=?',
                                     (assignment_id,)).fetchone()
            if row is None:
                raise KeyError(assignment_id)
            changed = {key: value for key, value in fields.items() if row[key] != value}
            if changed or notice:
                assignments = ','.join(f'{key}=?' for key in changed)
                connection.execute(
                    f'''UPDATE delegation_assignments SET {assignments + ',' if assignments else ''}
                        revision=revision+1,updated_at=?{',lifecycle_at=?' if lifecycle else ''}
                        WHERE assignment_id=?''',
                    (*changed.values(), now, *((now,) if lifecycle else ()), assignment_id),
                )
            if notice:
                kind, summary = notice
                refs = fields.get('evidence_refs', row['evidence_refs'])
                connection.execute(
                    '''INSERT INTO delegation_notices
                       (notice_id,assignment_id,scope,kind,status,summary,evidence_refs,created_at,updated_at)
                       VALUES (?,?,?,?,'pending',?,?,?,?) ON CONFLICT(assignment_id,kind) DO NOTHING''',
                    (f'notice_{uuid.uuid4().hex}', assignment_id, row['scope'], kind, _clip(summary, 1200),
                     refs, now, now),
                )
            updated = connection.execute('SELECT * FROM delegation_assignments WHERE assignment_id=?',
                                         (assignment_id,)).fetchone()
        return self._decode(updated)

    # ----------------------------------------------------------- authority
    def authorize_host(self, principal: UserPrincipal, scope: str, allowed: bool = True) -> dict[str, Any]:
        """Host grant for the delegation role; launches fail closed without it."""
        return self.runtime.set_grant(principal, scope, ROLE, TOOL_NAME, allowed)

    def _intent(self, principal: UserPrincipal, scope: str, intent_id: str) -> dict[str, Any]:
        TeamRuntime._require_user(principal, scope)
        intent = self._row('SELECT * FROM user_intents WHERE intent_id=?', (_text(intent_id, 'intent ID', 200),))
        if (intent is None or intent['scope'] != scope or intent['principal_id'] != principal.principal_id
                or native_voice_wrapper(intent['text'], intent['source_ref'])):
            raise DelegationRefused('provenance_rejected',
                                    'authorizing user intent does not exist for this principal and scope')
        return intent

    # ------------------------------------------------------------ inventory
    def _run_records(self) -> list[dict[str, Any]]:
        records = []
        for directory in self.run_root.iterdir():
            if not directory.is_dir() or directory.is_symlink():
                continue
            try:
                run, _ = _read_json(directory / 'RUN.json')
                status, _ = _read_json(directory / 'STATUS.json')
            except (OSError, ValueError):
                continue
            records.append({'run_id': run.get('run_id'), 'cwd': run.get('cwd'),
                            'orchestration_root': run.get('orchestration_root'), 'state': status.get('state'),
                            'directory': directory})
        return records

    def inventory(self) -> dict[str, Any]:
        """Live agent-lead runs in the run root: per-worktree occupancy and unbound leads under this root."""
        bound = {row['run_id'] for row in self._rows(
            'SELECT run_id FROM delegation_assignments WHERE run_id IS NOT NULL')}
        live = [item for item in self._run_records() if item['state'] in PROGRESS_STATES]
        return {
            'live_runs': [{key: item[key] for key in ('run_id', 'cwd', 'orchestration_root', 'state')}
                          for item in live],
            'unbound_root_runs': sorted(item['run_id'] for item in live
                                        if item['orchestration_root'] == self.orchestration_root and
                                        item['run_id'] not in bound),
        }

    def capacity(self, *, scan: bool = True) -> dict[str, Any]:
        owned = self._rows(
            f"SELECT assignment_id,status FROM delegation_assignments WHERE status IN "
            f"({','.join('?' * len(CAP_STATES))})", sorted(CAP_STATES))
        if not scan:
            return {'max': self.max_heavyweight, 'owned_active': len(owned), 'unbound_root_runs': 'not scanned'}
        unbound = self.inventory()['unbound_root_runs']
        return {'max': self.max_heavyweight, 'owned_active': len(owned), 'unbound_root_runs': unbound,
                'available': max(0, self.max_heavyweight - len(owned) - len(unbound))}

    # --------------------------------------------------------------- launch
    def assign(
        self,
        principal: UserPrincipal,
        scope: str,
        *,
        intent_id: str,
        label: str,
        mission: str,
        acceptance_criteria: Sequence[str],
        worktree: str,
        agent: str,
        model: str | None = None,
        effort: str | None = None,
        review_required: bool = False,
        supersedes: str | None = None,
        tmux_session: str | None = None,
    ) -> dict[str, Any]:
        """Launch one bounded delegated lead.  Returns ``{'status': ..., 'assignment': ...}``; never retries."""
        if not isinstance(label, str) or not LABEL.fullmatch(label):
            raise ValueError('invalid assignment label')
        mission = _text(mission, 'mission', 16000)
        if (not isinstance(acceptance_criteria, Sequence) or isinstance(acceptance_criteria, str) or
                not acceptance_criteria):
            raise ValueError('acceptance criteria are required')
        acceptance = [_text(item, 'acceptance criterion', 2000) for item in acceptance_criteria]
        if agent not in AGENTS:
            raise ValueError('unsupported agent')
        worktree = str(Path(_text(worktree, 'worktree', 4096)))
        if not Path(worktree).is_absolute():
            raise ValueError('worktree must be absolute')
        intent = self._intent(principal, scope, intent_id)
        request = {'scope': scope, 'label': label, 'intent_id': intent_id, 'mission': mission,
                   'acceptance': acceptance, 'worktree': worktree, 'agent': agent, 'model': model,
                   'effort': effort, 'review_required': bool(review_required), 'supersedes': supersedes,
                   'orchestration_root': self.orchestration_root}
        operation_id = 'delegation:' + _sha({'scope': scope, 'label': label, 'intent_id': intent_id})[:32]
        with self._lock:
            existing = self._row('SELECT * FROM delegation_assignments WHERE operation_id=?', (operation_id,))
            if existing:
                if existing['request_sha256'] != _sha(request):
                    raise RequestConflict('this intent already authorized a different assignment for the label')
                return {'status': 'existing', 'assignment': self._decode(existing)}
            self._admit(scope, label, intent, supersedes, worktree)
            assignment_id = f'delegation_{uuid.uuid4().hex}'
            now = self.clock()
            with self.runtime.lock, self.runtime._transaction() as connection:
                basis = self.runtime._mandate_in(connection, scope)
                connection.execute(
                    '''INSERT INTO delegation_assignments
                       (assignment_id,operation_id,request_sha256,scope,label,principal_id,intent_id,
                        intent_mandate_revision,basis_mandate_revision,orchestration_root,worktree,agent,model,effort,
                        mission,acceptance,review_required,launched_by,status,evidence_refs,supersedes,revision,
                        created_at,updated_at,lifecycle_at,observed_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'coordinator','authorized','[]',?,1,?,?,?,0)''',
                    (assignment_id, operation_id, _sha(request), scope, label, principal.principal_id, intent_id,
                     intent['mandate_revision'], basis, self.orchestration_root, worktree, agent, model, effort,
                     mission, _json(acceptance), int(bool(review_required)), supersedes, now, now, now),
                )
                if supersedes:
                    connection.execute('UPDATE delegation_assignments SET superseded_by=? WHERE assignment_id=?',
                                       (assignment_id, supersedes))
            return self._launch(principal, assignment_id, intent, tmux_session)

    def _admit(self, scope: str, label: str, intent: Mapping[str, Any], supersedes: str | None,
               worktree: str) -> None:
        """Deterministic pre-launch context check: duplicates, stale mandate/blocked lifecycle, isolation, cap."""
        current = self._rows(
            '''SELECT * FROM delegation_assignments WHERE scope=? AND label=? AND superseded_by IS NULL
               ORDER BY created_at DESC''', (scope, label))
        if any(row['status'] in OPEN_STATES for row in current):
            open_row = next(row for row in current if row['status'] in OPEN_STATES)
            raise DelegationRefused('duplicate', f"label already has open assignment {open_row['assignment_id']} "
                                                 f"({open_row['status']}); not launching another lead")
        if current and supersedes is None:
            raise DelegationRefused('context_check_required',
                                    f"label has prior assignment {current[0]['assignment_id']} "
                                    f"({current[0]['status']}); reassignment must name it in supersedes")
        if supersedes is not None:
            previous = next((row for row in current if row['assignment_id'] == supersedes), None)
            if previous is None:
                raise DelegationRefused('context_check_required',
                                        'supersedes must name the current assignment for this label')
            if previous['status'] not in REASSIGNABLE:
                raise DelegationRefused('context_check_required',
                                        f"previous assignment is {previous['status']}; reconcile it first")
            if (intent['created_at'] <= previous['lifecycle_at'] or
                    intent['mandate_revision'] <= previous['basis_mandate_revision']):
                raise DelegationRefused('stale_authority',
                                        'reassignment needs a user intent newer than the previous outcome')
        probe = self.worktree_probe(worktree)
        if not probe.get('linked') or probe.get('toplevel') != str(Path(worktree).resolve()):
            raise DelegationRefused('worktree_not_isolated', 'delegated leads require an isolated git worktree root')
        occupied = self._rows(
            f'''SELECT assignment_id FROM delegation_assignments WHERE worktree=? AND status IN
                ({','.join('?' * len(OPEN_STATES))})''', (worktree, *sorted(OPEN_STATES)))
        inventory = self.inventory()
        live_here = [item['run_id'] for item in inventory['live_runs']
                     if item['cwd'] and str(Path(item['cwd']).resolve()) == str(Path(worktree).resolve())]
        if occupied or live_here:
            raise DelegationRefused('worktree_busy', 'worktree already has a live or unreconciled lead: ' +
                                    ', '.join([row['assignment_id'] for row in occupied] + live_here))
        capacity = self.capacity()
        if capacity['available'] < 1:
            raise DelegationRefused('capacity', f"heavyweight lead cap {self.max_heavyweight} reached "
                                                f"({capacity['owned_active']} owned, "
                                                f"{len(capacity['unbound_root_runs'])} other leads under the root)")

    def _launch(self, principal: UserPrincipal, assignment_id: str, intent: Mapping[str, Any],
                tmux_session: str | None) -> dict[str, Any]:
        item = self.assignment(assignment_id)
        scope = item['scope']
        identity = {'kind': 'agent-lead-worktree', 'worktree': item['worktree'],
                    'orchestration_root': self.orchestration_root}
        target_id = f"delegation:{hashlib.sha256((scope + chr(0) + item['worktree']).encode()).hexdigest()[:24]}"
        try:
            target = self.runtime.register_target(principal, target_id, scope, _json(identity))
            task = self.runtime.create_task(
                scope, ROLE, f"Delegated lead {item['label']}: {_clip(item['mission'], 160)}", target_id)
            task = self.runtime.claim_task(task['task_id'], f'delegation:{assignment_id}')
        except (TeamRuntimeError, KeyError, ValueError) as error:
            item = self._update(assignment_id, lifecycle=True, status='not_started',
                                status_reason=f'{type(error).__name__}: {_clip(error, 200)}')
            return {'status': 'not_started', 'reason': type(error).__name__, 'assignment': item}
        item = self._update(assignment_id, status='launching', task_id=task['task_id'], target_id=target_id,
                            target_generation=target['generation'], owner_id=task['owner_id'],
                            owner_generation=task['owner_generation'])
        mission = (
            f"Delegated assignment {assignment_id} {_marker(item['operation_id'])} under orchestration root "
            f"{self.orchestration_root}.\nAuthorizing user intent {item['intent_id']}: {_clip(intent['text'], 1200)!r}\n"
            f"Work only in the isolated worktree {item['worktree']}.\n\n{item['mission']}"
        )
        arguments = {'agent': item['agent'], 'name': f"{item['label']}"[:40], 'cwd': item['worktree'],
                     'mission': mission, 'acceptance_criteria': item['acceptance'],
                     'orchestration_root': self.orchestration_root, 'model': item['model'],
                     'effort': item['effort'], 'tmux_session': tmux_session}
        try:
            effect = self.runtime.execute_tool(
                operation_id=item['operation_id'], task_id=task['task_id'], owner_id=task['owner_id'],
                owner_generation=task['owner_generation'], tool_name=TOOL_NAME, arguments=arguments,
                target_id=target_id, target_generation=target['generation'],
            )
        except (GrantDenied, Fenced, EffectConflict) as error:
            code = {GrantDenied: 'not_authorized', Fenced: 'stale_mandate',
                    EffectConflict: 'unreconciled_effect'}[type(error)]
            self.runtime.fail_task(task['task_id'], task['owner_id'], task['owner_generation'], f'{code}: {error}')
            item = self._update(assignment_id, lifecycle=True, status='not_started', status_reason=code)
            return {'status': 'not_started', 'reason': code, 'assignment': item}
        return self._settle_launch(item, effect)

    def _settle_launch(self, item: dict[str, Any], effect: Mapping[str, Any]) -> dict[str, Any]:
        status = effect['status']
        output = effect.get('output') or {}
        if status == 'known_failure':
            self.runtime.fail_task(item['task_id'], item['owner_id'], item['owner_generation'],
                                   'agent-lead preflight failed without a live process')
            item = self._update(item['assignment_id'], lifecycle=True, status='launch_failed',
                                status_reason='preflight_failed', run_id=output.get('run_id'),
                                evidence_refs=effect.get('evidence_refs') or [])
            return {'status': 'launch_failed', 'assignment': item}
        if status != 'verified_success':
            item = self._update(item['assignment_id'], lifecycle=True, status='launch_uncertain',
                                status_reason=f"launch effect {status}; not retried")
            return {'status': 'launch_uncertain', 'assignment': item}
        return self._bind(item, output.get('run_id'), 'launch_output')

    def _bind(self, item: dict[str, Any], run_id: Any, how: str) -> dict[str, Any]:
        try:
            binding = self._verify_run(item, read_run(self.run_root, run_id))
        except (EvidenceRejected, ValueError, OSError, TypeError) as error:
            item = self._update(item['assignment_id'], lifecycle=True, status='evidence_rejected',
                                status_reason=f'{how}: {type(error).__name__}: {_clip(error, 200)}',
                                notice=('blocker', f"Delegated lead {item['label']} launched but its run identity "
                                                   'could not be verified; root action is required.'))
            return {'status': 'evidence_rejected', 'assignment': item}
        item = self._update(item['assignment_id'], lifecycle=True, status='running', status_reason=how,
                            run_id=binding['run_id'], binding=binding, owner_state=binding['state'],
                            evidence_refs=[f"agent-lead:{binding['run_id']}:run"])
        return {'status': 'running', 'assignment': item}

    def _verify_run(self, item: Mapping[str, Any], run: Mapping[str, Any]) -> dict[str, Any]:
        record, task = run['run'], run['task']
        marker = _marker(item['operation_id']) if item['launched_by'] == 'coordinator' else None
        if marker and marker not in task.get('mission', ''):
            raise EvidenceRejected('run task is not bound to this assignment operation')
        if record.get('orchestration_root') != self.orchestration_root:
            raise EvidenceRejected('run orchestration root differs')
        if str(Path(record.get('cwd', '')).resolve()) != str(Path(item['worktree']).resolve()):
            raise EvidenceRejected('run working directory differs from the assigned worktree')
        if record.get('agent') != item['agent']:
            raise EvidenceRejected('run agent differs from the assignment')
        if (record.get('git') or {}).get('is_worktree') is not True:
            raise EvidenceRejected('run is not recorded in an isolated git worktree')
        tmux = record.get('tmux') if isinstance(record.get('tmux'), dict) else {}
        session_id = record.get('provider_session_id')
        return {
            'run_id': run['run_id'], 'run_dir': str(run['directory']), 'task_sha256': run['task_sha256'],
            'agent': record.get('agent'), 'model': record.get('model'), 'effort': record.get('effort'),
            'name': record.get('name'), 'cwd': record.get('cwd'), 'branch': record.get('branch'),
            'orchestration_root': record.get('orchestration_root'),
            'provider_session_id': session_id, 'identity_mode': record.get('identity_mode'),
            'tmux': {key: tmux[key] for key in ('socket', 'session', 'window', 'target', 'pane_id', 'window_id',
                                                 'attach_command') if key in tmux},
            'state': run['status'].get('state'),
            'speakability': {
                'live_input': False,
                'surface': PROVIDER_SURFACE.get(record.get('agent'), 'unknown provider surface'),
                'observable_via': 'agent-lead status/RECEIPT and the tmux window' if tmux else 'agent-lead status',
                'resume': ('resuming the provider session starts a new process from history; it is not control of '
                           'this live worker') if session_id else 'no provider session identity was recorded',
            },
        }

    def reconcile_launch(self, assignment_id: str) -> dict[str, Any]:
        """Resolve an uncertain launch from run-root evidence only; never launches."""
        item = self.assignment(assignment_id)
        if item['status'] != 'launch_uncertain':
            return {'status': item['status'], 'assignment': item}
        marker = _marker(item['operation_id'])
        matches = []
        for record in self._run_records():
            try:
                task, _ = _read_json(record['directory'] / 'TASK.json')
            except (OSError, ValueError):
                continue
            if marker in str(task.get('mission', '')):
                matches.append(record['run_id'])
        if len(matches) == 1:
            return self._bind(item, matches[0], 'reconciled_from_run_root')
        if len(matches) > 1:
            item = self._update(assignment_id, lifecycle=True, status='evidence_rejected',
                                status_reason='multiple runs claim this operation',
                                notice=('blocker', f"Delegated lead {item['label']} has several runs for one "
                                                   'operation; root action is required.'))
            return {'status': 'evidence_rejected', 'assignment': item, 'matches': matches}
        return {'status': 'launch_uncertain', 'assignment': item, 'matches': []}

    def track_existing(self, principal: UserPrincipal, scope: str, *, intent_id: str, label: str, run_id: str,
                       review_required: bool = False) -> dict[str, Any]:
        """Explicitly track an already-launched agent-lead run under this root instead of launching a duplicate."""
        if not isinstance(label, str) or not LABEL.fullmatch(label):
            raise ValueError('invalid assignment label')
        intent = self._intent(principal, scope, intent_id)
        run = read_run(self.run_root, run_id)
        if self._row('SELECT 1 FROM delegation_assignments WHERE run_id=?', (run['run_id'],)):
            raise DelegationRefused('duplicate', 'run is already tracked')
        if self._row(f'''SELECT 1 FROM delegation_assignments WHERE scope=? AND label=? AND superseded_by IS NULL
                         AND status IN ({','.join('?' * len(OPEN_STATES))})''', (scope, label, *sorted(OPEN_STATES))):
            raise DelegationRefused('duplicate', 'label already has an open assignment')
        record = run['run']
        request = {'scope': scope, 'label': label, 'intent_id': intent_id, 'run_id': run['run_id']}
        assignment_id = f'delegation_{uuid.uuid4().hex}'
        now = self.clock()
        with self.runtime.lock, self.runtime._transaction() as connection:
            basis = self.runtime._mandate_in(connection, scope)
            connection.execute(
                '''INSERT INTO delegation_assignments
                   (assignment_id,operation_id,request_sha256,scope,label,principal_id,intent_id,
                    intent_mandate_revision,basis_mandate_revision,orchestration_root,worktree,agent,model,effort,
                    mission,acceptance,review_required,launched_by,status,evidence_refs,revision,
                    created_at,updated_at,lifecycle_at,observed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'preexisting','authorized','[]',1,?,?,?,0)''',
                (assignment_id, f"delegation-track:{run['run_id']}", _sha(request), scope, label,
                 principal.principal_id, intent_id, intent['mandate_revision'], basis, self.orchestration_root,
                 str(record.get('cwd', '')), str(record.get('agent', '')), record.get('model'), record.get('effort'),
                 run['task'].get('mission', ''), _json(run['task'].get('acceptance_criteria', [])),
                 int(bool(review_required)), now, now, now),
            )
        task = self.runtime.create_task(scope, ROLE, f"Tracked lead {label}: {_clip(run['task'].get('mission'), 160)}")
        task = self.runtime.claim_task(task['task_id'], f'delegation:{assignment_id}')
        item = self._update(assignment_id, task_id=task['task_id'], owner_id=task['owner_id'],
                            owner_generation=task['owner_generation'])
        return self._bind(item, run['run_id'], 'tracked_preexisting')

    # ------------------------------------------------------------ lifecycle
    def recover(self) -> list[dict[str, Any]]:
        """Resolve rows interrupted around launch from the durable effect record; never re-invokes the tool."""
        recovered = []
        with self.runtime.lock, self.runtime._transaction() as connection:
            connection.execute("UPDATE delegation_notices SET status='uncertain',updated_at=? WHERE status='delivering'",
                               (self.clock(),))
        for row in self._rows("SELECT * FROM delegation_assignments WHERE status IN ('authorized','launching') "
                              "AND launched_by='coordinator'"):
            effect = self.runtime.effect(row['operation_id'])
            item = self._decode(row)
            if effect is None:
                if row['task_id']:
                    task = self.runtime.task(row['task_id'])
                    if task['status'] == 'running':
                        self.runtime.fail_task(row['task_id'], row['owner_id'], row['owner_generation'],
                                               'interrupted before the launch effect was recorded')
                result = {'status': 'not_started', 'assignment': self._update(
                    row['assignment_id'], lifecycle=True, status='not_started', status_reason='interrupted_before_launch')}
            elif effect['status'] in {'attempting', 'uncertain', 'partial_success'}:
                result = {'status': 'launch_uncertain', 'assignment': self._update(
                    row['assignment_id'], lifecycle=True, status='launch_uncertain',
                    status_reason=f"launch effect {effect['status']} after restart; not retried")}
            else:
                result = self._settle_launch(item, effect)
            recovered.append(result)
        return recovered

    def tick(self) -> list[dict[str, Any]]:
        observed = []
        for item in self._rows("SELECT * FROM delegation_assignments WHERE status IN ('running','awaiting_review')"):
            item = self._decode(item)
            try:
                observed.append(self._observe(item))
            except EvidenceRejected as error:
                observed.append(self._update(
                    item['assignment_id'], lifecycle=True, status='evidence_rejected',
                    observation_error=f'EvidenceRejected: {_clip(error, 200)}',
                    notice=('blocker', f"Delegated lead {item['label']} (run {item['run_id']}) evidence could not be "
                                       'verified; root action is required.')))
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                observed.append(self._update(item['assignment_id'], observation_error=type(error).__name__))
            finally:
                with self.runtime.lock, self.runtime._transaction() as connection:
                    connection.execute('UPDATE delegation_assignments SET observed_at=? WHERE assignment_id=?',
                                       (self.clock(), item['assignment_id']))
        return observed

    def _observe(self, item: dict[str, Any]) -> dict[str, Any]:
        run = read_run(self.run_root, item['run_id'])
        binding = item['binding']
        if run['task_sha256'] != binding['task_sha256']:
            raise EvidenceRejected('registered run task changed')
        current = self._verify_run(item, run)
        if any(current[key] != binding[key] for key in ('agent', 'cwd', 'orchestration_root', 'provider_session_id')):
            raise EvidenceRejected('run identity changed')
        state = run['status'].get('state')
        if item['status'] == 'awaiting_review':
            return self._observe_review(item, state)
        if state in PROGRESS_STATES:
            return self._update(item['assignment_id'], owner_state=state, observation_error=None)
        if state == 'failed_no_receipt':
            detail = run['status'].get('failure_code') or 'no receipt'
            refs = [f"agent-lead:{item['run_id']}:status:failed_no_receipt"]
            self._commit(item, f'Delegated lead ended without a receipt ({detail}).', refs, blocked=True)
            return self._update(item['assignment_id'], lifecycle=True, status='blocked', owner_state=state,
                                status_reason=f'failed_no_receipt: {detail}', evidence_refs=refs,
                                observation_error=None,
                                notice=('blocker', f"Delegated lead {item['label']} (run {item['run_id']}) ended "
                                                   f'without a receipt ({detail}); needs direction before reassignment.'))
        if state not in TERMINAL_STATES:
            raise EvidenceRejected('owner state is unsupported')
        receipt, digest = self.validator.validate(run)
        refs = [f"agent-lead:{item['run_id']}:receipt:{digest}"]
        summary = _clip(receipt.get('summary'), 900)
        outcome = receipt.get('outcome')
        if outcome != 'complete':
            remaining = '; '.join(str(entry) for entry in receipt.get('remaining_work') or [] if entry)
            text = f"{summary} Remaining: {_clip(remaining, 400)}" if remaining else summary
            commit = self._commit(item, text, refs, blocked=True)
            return self._update(
                item['assignment_id'], lifecycle=True, status='blocked', owner_state=state,
                status_reason=f'receipt outcome {outcome}', evidence_refs=refs, result_summary=text,
                observation_error=None, **commit,
                notice=('blocker', f"Delegated lead {item['label']} (run {item['run_id']}) ended {outcome}: {text} "
                                   'Needs direction before reassignment.'))
        if item['review_required']:
            item = self._update(item['assignment_id'], lifecycle=True, status='awaiting_review', owner_state=state,
                                status_reason='owner receipt validated; release contract requires review',
                                evidence_refs=refs, result_summary=summary, observation_error=None)
            return self._observe_review(item, state)
        commit = self._commit(item, summary, refs, blocked=False)
        return self._update(
            item['assignment_id'], lifecycle=True, status='owner_complete', owner_state=state,
            status_reason='owner receipt validated; not independently reviewed', evidence_refs=refs,
            result_summary=summary, observation_error=None, **commit,
            notice=('result', f"Delegated lead {item['label']} (run {item['run_id']}) reported complete with a "
                              f'validated receipt (owner result, not independently reviewed): {summary}'))

    def _observe_review(self, item: dict[str, Any], state: str) -> dict[str, Any]:
        # Reviewed completion is owned by the existing supervisor; its notice is the single attention route.
        supervised = self.supervision.run(item['scope'], item['run_id'])
        if supervised is None or supervised['status'] in {'authorized', 'running', 'awaiting_review'}:
            reason = 'awaiting registered independent review' if supervised else 'review not registered with supervisor'
            return self._update(item['assignment_id'], owner_state=state, status_reason=reason)
        refs = item['evidence_refs'] + [f"supervision:{supervised['supervision_id']}:revision:{supervised['revision']}"]
        if supervised['status'] == 'complete':
            commit = self._commit(item, f"{item['result_summary']} Independent review passed.", refs, blocked=False)
            return self._update(item['assignment_id'], lifecycle=True, status='reviewed_complete',
                                status_reason='supervisor recorded receipt-bound review pass', evidence_refs=refs,
                                **commit)
        commit = self._commit(item, f"Review of {item['run_id']} did not pass ({supervised['status']}).", refs,
                              blocked=True)
        return self._update(item['assignment_id'], lifecycle=True, status='review_failed',
                            status_reason=f"supervisor status {supervised['status']}", evidence_refs=refs, **commit)

    def _commit(self, item: Mapping[str, Any], text: str, refs: list[str], *, blocked: bool) -> dict[str, Any]:
        if not item.get('task_id') or item.get('result_commit_id'):
            return {}
        result = RoleResult(summary=_clip(text, 900),
                            holes=(Hole(_clip(text, 900), tuple(refs)),) if blocked else (),
                            findings=() if blocked else (Finding(_clip(text, 900), tuple(refs)),))
        commit = self.runtime.commit_role_result(item['task_id'], item['owner_id'], item['owner_generation'], result)
        return {'result_commit_id': commit['commit_id'], 'result_commit_status': commit['status']}

    # ------------------------------------------------------ context/attention
    def context_checks(self, scope: str, limit: int = 8) -> list[dict[str, Any]]:
        """Deterministic stale/blocked/uncertain checks for the assistant or a scheduled role to reason over."""
        current_mandate = self.runtime.mandate_revision(scope)
        checks = []
        rows = self._rows('''SELECT * FROM delegation_assignments WHERE scope=? AND superseded_by IS NULL
                             ORDER BY updated_at DESC LIMIT 32''', (scope,))
        for row in rows:
            item = self._decode(row)
            ref = {'assignment_id': item['assignment_id'], 'label': item['label'], 'run_id': item['run_id'],
                   'status': item['status']}
            if item['status'] in {'launch_uncertain', 'evidence_rejected'}:
                checks.append(ref | {'check': 'root_reconciliation_required', 'reason': item['status_reason'],
                                     'retry': 'never automatic'})
            if item['status'] in {'blocked', 'review_failed'}:
                checks.append(ref | {'check': 'blocked_needs_direction', 'reason': item['status_reason'],
                                     'reassignment': 'requires a newer user intent and supersedes'})
            if item['status'] == 'awaiting_review':
                checks.append(ref | {'check': 'awaiting_review', 'reason': item['status_reason']})
            if item['status'] in OPEN_STATES | {'owner_complete', 'reviewed_complete', 'blocked'} and \
                    current_mandate > item['basis_mandate_revision']:
                changes = self._changes_since(scope, item['basis_mandate_revision'], item['created_at'])
                checks.append(ref | {'check': 'mandate_advanced_since_assignment',
                                     'basis_mandate_revision': item['basis_mandate_revision'],
                                     'current_mandate_revision': current_mandate,
                                     'result_commit_status': item['result_commit_status'],
                                     'changes': changes})
        return checks[:limit]

    def _changes_since(self, scope: str, revision: int, created_at: float) -> list[dict[str, Any]]:
        intents = self._rows('''SELECT intent_id AS ref,'user_intent' AS kind,text,created_at FROM user_intents
                                WHERE scope=? AND mandate_revision>? ORDER BY created_at LIMIT 4''', (scope, revision))
        decisions = self._rows('''SELECT decision_id AS ref,'decision' AS kind,decision_key||'='||value AS text,
                                         created_at FROM decisions WHERE scope=? AND created_at>?
                                  ORDER BY created_at LIMIT 4''', (scope, created_at))
        commitments = self._rows('''SELECT commitment_id AS ref,'commitment' AS kind,text,created_at FROM commitments
                                    WHERE scope=? AND updated_at>? ORDER BY updated_at LIMIT 4''', (scope, created_at))
        return [row | {'text': _clip(row['text'], 240)}
                for row in sorted(intents + decisions + commitments, key=lambda row: row['created_at'])][:8]

    def context(self, scope: str) -> dict[str, Any]:
        rows = self.assignments(scope, limit=9)
        total = self._row('SELECT count(*) AS n FROM delegation_assignments WHERE scope=?', (scope,))['n']
        keep = ('assignment_id', 'label', 'status', 'status_reason', 'intent_id', 'run_id', 'owner_state',
                'review_required', 'launched_by', 'result_summary', 'result_commit_status', 'evidence_refs',
                'basis_mandate_revision', 'supersedes', 'observation_error', 'updated_at')
        delegations = []
        for row in rows[:8]:
            entry = {key: row[key] for key in keep}
            binding = row['binding'] or {}
            entry['binding'] = {key: binding.get(key) for key in (
                'agent', 'model', 'cwd', 'branch', 'provider_session_id', 'identity_mode', 'tmux', 'speakability')}
            delegations.append(entry)
        notices = self.notices(scope)
        return {'delegations': delegations, 'delegation_checks': self.context_checks(scope),
                'delegation_inbox': notices[:8], 'delegation_capacity': self.capacity(scan=False),
                'context_window': {'delegations': {'total_matching': total, 'included': len(delegations),
                                                   'content_omitted': total > len(delegations)},
                                   'delegation_inbox': {'total_matching': len(notices),
                                                        'included': min(8, len(notices))}}}

    def notices(self, scope: str, *, include_submitted: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        clause = '' if include_submitted else " AND status!='submitted'"
        rows = self._rows(f'SELECT * FROM delegation_notices WHERE scope=?{clause} ORDER BY created_at LIMIT ?',
                          (scope, limit))
        return [row | {'evidence_refs': json.loads(row['evidence_refs'])} for row in rows]

    def claim_notice(self, scope: str) -> dict[str, Any] | None:
        with self.runtime.lock, self.runtime._transaction() as connection:
            row = connection.execute("SELECT * FROM delegation_notices WHERE scope=? AND status='pending' "
                                     'ORDER BY created_at LIMIT 1', (scope,)).fetchone()
            if row is None:
                return None
            connection.execute("UPDATE delegation_notices SET status='delivering',updated_at=? WHERE notice_id=?",
                               (self.clock(), row['notice_id']))
        return next(item for item in self.notices(scope) if item['notice_id'] == row['notice_id'])

    def settle_notice(self, scope: str, notice_id: str, outcome: str) -> dict[str, Any]:
        """``submitted`` means handed to the assistant turn; it is not playback or user acknowledgment."""
        if outcome not in NOTICE_OUTCOMES:
            raise ValueError('invalid notice outcome')
        with self.runtime.lock, self.runtime._transaction() as connection:
            row = connection.execute('SELECT * FROM delegation_notices WHERE notice_id=? AND scope=?',
                                     (notice_id, scope)).fetchone()
            if row is None:
                raise KeyError(notice_id)
            if row['status'] != outcome:
                if row['status'] != 'delivering':
                    raise ValueError('notice is not in delivery')
                connection.execute('UPDATE delegation_notices SET status=?,updated_at=? WHERE notice_id=?',
                                   (outcome, self.clock(), notice_id))
        return next(item for item in self.notices(scope, include_submitted=True) if item['notice_id'] == notice_id)
