from __future__ import annotations

import fcntl
import hashlib
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from itertools import zip_longest
from pathlib import Path
from typing import Any, Iterable, Mapping
from . import memory

from .models import (
    AuthenticationRequired,
    ConfirmedToolFailure,
    CursorConflict,
    DecisionProposal,
    EffectConflict,
    Fenced,
    GrantDenied,
    Hole,
    IntakeConflict,
    RoleContext,
    RoleResult,
    ScopeDenied,
    SourceEvent,
    StaleRevision,
    Tool,
    ToolResult,
    UserPrincipal,
)

TOOL_STATUSES = {'verified_success', 'known_failure', 'partial_success', 'uncertain'}
BATCH_RETENTION_SECONDS = 2 * 86400
BATCH_PRUNE_PER_ACCEPT = 20


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _decode(value: str | None) -> Any:
    return json.loads(value) if value is not None else None


def _id(prefix: str) -> str:
    return f'{prefix}_{uuid.uuid4().hex}'


class TeamRuntime:
    def __init__(self, path: str | Path, tools: Iterable[Tool] = (), *, pull_forward: bool = True):
        path = Path(path).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.lock = threading.RLock()
        self._owner_file = open(str(path) + '.owner', 'a')
        try:
            fcntl.flock(self._owner_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._owner_file.close()
            raise RuntimeError(f'team database already has an active runtime: {path}') from None
        try:
            self.connection = sqlite3.connect(path, check_same_thread=False, timeout=5)
            self.connection.row_factory = sqlite3.Row
            self.connection.execute('PRAGMA journal_mode=WAL')
            self.connection.execute('PRAGMA synchronous=FULL')
            self.connection.execute('PRAGMA foreign_keys=ON')
            self.tools = {tool.name: tool for tool in tools}
            self.pull_forward = pull_forward
            self._create_schema()
            self.recover()
        except BaseException:
            if hasattr(self, 'connection'):
                self.connection.close()
            self._owner_file.close()
            raise

    def _create_schema(self) -> None:
        self.connection.executescript('''
            CREATE TABLE IF NOT EXISTS source_cursors (
                scope TEXT NOT NULL,
                source_id TEXT NOT NULL,
                cursor TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (scope, source_id)
            );
            CREATE TABLE IF NOT EXISTS source_batches (
                scope TEXT NOT NULL,
                source_id TEXT NOT NULL,
                cursor TEXT NOT NULL,
                previous_cursor TEXT,
                signature TEXT NOT NULL,
                accepted_at REAL NOT NULL,
                PRIMARY KEY (scope, source_id, cursor)
            );
            CREATE TABLE IF NOT EXISTS source_events (
                event_id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                source_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                revision INTEGER NOT NULL CHECK (revision > 0),
                payload TEXT NOT NULL,
                evidence_ref TEXT NOT NULL,
                disposition TEXT NOT NULL CHECK (disposition IN ('pending', 'processed', 'rejected')),
                disposition_note TEXT,
                accepted_at REAL NOT NULL,
                UNIQUE (scope, source_id, item_id, revision)
            );
            CREATE INDEX IF NOT EXISTS source_events_pending
                ON source_events(scope, disposition, accepted_at);
            CREATE TABLE IF NOT EXISTS source_monitor_status (
                scope TEXT NOT NULL,
                source_id TEXT NOT NULL,
                last_poll_at REAL NOT NULL,
                last_success_at REAL,
                last_error TEXT,
                poll_count INTEGER NOT NULL,
                accepted_events INTEGER NOT NULL,
                PRIMARY KEY (scope, source_id)
            );
            CREATE TABLE IF NOT EXISTS mandates (
                scope TEXT PRIMARY KEY,
                revision INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_intents (
                intent_id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                text TEXT NOT NULL,
                source_ref TEXT NOT NULL,
                principal_id TEXT NOT NULL,
                mandate_revision INTEGER NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS decisions (
                decision_id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                decision_key TEXT NOT NULL,
                value TEXT NOT NULL,
                revision INTEGER NOT NULL,
                authority TEXT NOT NULL CHECK (authority = 'authenticated_user'),
                evidence_ref TEXT NOT NULL,
                supersedes TEXT,
                superseded_by TEXT,
                created_at REAL NOT NULL,
                UNIQUE (scope, decision_key, revision),
                FOREIGN KEY (supersedes) REFERENCES decisions(decision_id),
                FOREIGN KEY (superseded_by) REFERENCES decisions(decision_id)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS decisions_current
                ON decisions(scope, decision_key) WHERE superseded_by IS NULL;
            CREATE TABLE IF NOT EXISTS decision_proposals (
                proposal_id TEXT PRIMARY KEY,
                task_id TEXT,
                scope TEXT NOT NULL,
                decision_key TEXT NOT NULL,
                value TEXT NOT NULL,
                evidence_ref TEXT NOT NULL,
                proposer TEXT NOT NULL,
                based_on_revision INTEGER,
                status TEXT NOT NULL CHECK (status IN ('pending', 'stale')),
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS commitments (
                commitment_id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                text TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('open', 'done')),
                revision INTEGER NOT NULL,
                source_ref TEXT NOT NULL,
                principal_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS targets (
                target_id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                exact_identity TEXT NOT NULL,
                generation INTEGER NOT NULL,
                active INTEGER NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                role TEXT NOT NULL,
                title TEXT NOT NULL,
                target_id TEXT,
                target_generation INTEGER,
                mandate_revision INTEGER NOT NULL,
                owner_id TEXT,
                owner_generation INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                FOREIGN KEY (target_id) REFERENCES targets(target_id)
            );
            CREATE TABLE IF NOT EXISTS responsibilities (
                responsibility_id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                role TEXT NOT NULL,
                interval_seconds REAL NOT NULL,
                next_run_at REAL NOT NULL,
                enabled INTEGER NOT NULL,
                version INTEGER NOT NULL,
                last_task_id TEXT
            );
            CREATE TABLE IF NOT EXISTS responsibility_backoff (
                responsibility_id TEXT PRIMARY KEY,
                failures INTEGER NOT NULL,
                until REAL NOT NULL,
                last_error TEXT
            );
            CREATE TABLE IF NOT EXISTS responsibility_runs (
                task_id TEXT PRIMARY KEY,
                responsibility_id TEXT NOT NULL,
                started_at REAL NOT NULL,
                FOREIGN KEY (task_id) REFERENCES tasks(task_id),
                FOREIGN KEY (responsibility_id) REFERENCES responsibilities(responsibility_id)
            );
            CREATE TABLE IF NOT EXISTS task_source_events (
                task_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                PRIMARY KEY (task_id, event_id),
                FOREIGN KEY (task_id) REFERENCES tasks(task_id),
                FOREIGN KEY (event_id) REFERENCES source_events(event_id)
            );
            CREATE TABLE IF NOT EXISTS role_event_consumption (
                responsibility_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                consumed_at REAL NOT NULL,
                PRIMARY KEY (responsibility_id, event_id),
                FOREIGN KEY (responsibility_id) REFERENCES responsibilities(responsibility_id),
                FOREIGN KEY (event_id) REFERENCES source_events(event_id),
                FOREIGN KEY (task_id) REFERENCES tasks(task_id)
            );
            CREATE TABLE IF NOT EXISTS work_commits (
                commit_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                owner_id TEXT NOT NULL,
                owner_generation INTEGER NOT NULL,
                mandate_revision INTEGER NOT NULL,
                status TEXT NOT NULL,
                summary TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE (task_id, version),
                FOREIGN KEY (task_id) REFERENCES tasks(task_id)
            );
            CREATE TABLE IF NOT EXISTS findings (
                finding_id TEXT PRIMARY KEY,
                commit_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                text TEXT NOT NULL,
                evidence_refs TEXT NOT NULL,
                current INTEGER NOT NULL,
                created_at REAL NOT NULL,
                FOREIGN KEY (commit_id) REFERENCES work_commits(commit_id)
            );
            CREATE TABLE IF NOT EXISTS holes (
                hole_id TEXT PRIMARY KEY,
                commit_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                description TEXT NOT NULL,
                evidence_refs TEXT NOT NULL,
                current INTEGER NOT NULL,
                created_at REAL NOT NULL,
                FOREIGN KEY (commit_id) REFERENCES work_commits(commit_id)
            );
            CREATE INDEX IF NOT EXISTS findings_current_context ON findings(scope,text,evidence_refs) WHERE current=1;
            CREATE INDEX IF NOT EXISTS holes_current_context ON holes(scope,description,evidence_refs) WHERE current=1;
            CREATE TABLE IF NOT EXISTS grants (
                scope TEXT NOT NULL,
                role TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                tool_version TEXT NOT NULL,
                allowed INTEGER NOT NULL,
                version INTEGER NOT NULL,
                principal_id TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (scope, role, tool_name)
            );
            CREATE TABLE IF NOT EXISTS effect_attempts (
                attempt_id TEXT PRIMARY KEY,
                operation_id TEXT NOT NULL UNIQUE,
                task_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                role TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                owner_generation INTEGER NOT NULL,
                mandate_revision INTEGER NOT NULL,
                target_id TEXT,
                target_generation INTEGER,
                target_identity TEXT,
                tool_name TEXT NOT NULL,
                tool_version TEXT NOT NULL,
                arguments TEXT NOT NULL,
                effectful INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                FOREIGN KEY (task_id) REFERENCES tasks(task_id)
            );
            CREATE TABLE IF NOT EXISTS effect_receipts (
                receipt_id TEXT PRIMARY KEY,
                attempt_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                output TEXT NOT NULL,
                evidence_refs TEXT NOT NULL,
                created_at REAL NOT NULL,
                FOREIGN KEY (attempt_id) REFERENCES effect_attempts(attempt_id)
            );
        ''')
        from .supervision import install_schema
        install_schema(self.connection)
        from .followups import create_schema
        create_schema(self.connection)
        from .loops import create_schema as create_loop_schema
        create_loop_schema(self.connection)
        self.connection.commit()

    @contextmanager
    def _transaction(self):
        with self.lock:
            self.connection.execute('BEGIN IMMEDIATE')
            try:
                yield self.connection
            except BaseException:
                self.connection.rollback()
                raise
            else:
                self.connection.commit()

    def close(self) -> None:
        with self.lock:
            self.connection.close()
            self._owner_file.close()

    def recover(self) -> int:
        with self._transaction() as connection:
            # A restart is the operator's retry signal (for example after switching engines).
            connection.execute('DELETE FROM responsibility_backoff')
            cursor = connection.execute(
                "UPDATE effect_attempts SET status='uncertain', updated_at=? WHERE status='attempting'",
                (time.time(),),
            )
            interrupted = connection.execute(
                """SELECT rr.responsibility_id FROM responsibility_runs rr
                   JOIN tasks t ON t.task_id=rr.task_id WHERE t.status='running'"""
            ).fetchall()
            connection.execute(
                """UPDATE tasks SET status='interrupted',updated_at=?
                   WHERE status='running' AND task_id IN (SELECT task_id FROM responsibility_runs)""",
                (time.time(),),
            )
            if self.pull_forward:
                for row in interrupted:
                    connection.execute(
                        'UPDATE responsibilities SET next_run_at=0 WHERE responsibility_id=?',
                        (row['responsibility_id'],),
                    )
            from .supervision import recover as recover_supervision
            return cursor.rowcount + recover_supervision(connection)

    def current_cursor(self, scope: str, source_id: str) -> str | None:
        with self.lock:
            row = self.connection.execute(
                'SELECT cursor FROM source_cursors WHERE scope=? AND source_id=?', (scope, source_id)
            ).fetchone()
            return row['cursor'] if row else None

    def accept_batch(
        self,
        scope: str,
        source_id: str,
        previous_cursor: str | None,
        cursor: str,
        events: Iterable[SourceEvent],
        *,
        _user_principal: UserPrincipal | None = None,
    ) -> int:
        if _user_principal is not None:
            self._require_user(_user_principal, scope)
        events = tuple(events)
        full_signature = _json([asdict(event) for event in events])
        signature = 'sha256:' + hashlib.sha256(full_signature.encode()).hexdigest()
        now = time.time()
        with self._transaction() as connection:
            replay = connection.execute(
                'SELECT signature FROM source_batches WHERE scope=? AND source_id=? AND cursor=?',
                (scope, source_id, cursor),
            ).fetchone()
            if replay:
                if replay['signature'] not in (signature, full_signature):
                    raise IntakeConflict('cursor was already committed with different events')
                return 0
            current = connection.execute(
                'SELECT cursor FROM source_cursors WHERE scope=? AND source_id=?', (scope, source_id)
            ).fetchone()
            current_cursor = current['cursor'] if current else None
            if current_cursor != previous_cursor:
                raise CursorConflict(f'expected cursor {previous_cursor!r}, found {current_cursor!r}')
            inserted = 0
            for event in events:
                payload = _json(event.payload)
                existing = connection.execute(
                    'SELECT scope,source_id,item_id,revision,payload,evidence_ref FROM source_events WHERE event_id=?',
                    (event.event_id,),
                ).fetchone()
                expected = (scope, source_id, event.item_id, event.revision, payload, event.evidence_ref)
                if existing:
                    actual = tuple(existing[key] for key in existing.keys())
                    if actual != expected:
                        raise IntakeConflict(f'event {event.event_id} changed during replay')
                    continue
                try:
                    connection.execute(
                        '''INSERT INTO source_events
                           (event_id,scope,source_id,item_id,revision,payload,evidence_ref,disposition,accepted_at)
                           VALUES (?,?,?,?,?,?,?,'pending',?)''',
                        (event.event_id, scope, source_id, event.item_id, event.revision,
                         payload, event.evidence_ref, now),
                    )
                except sqlite3.IntegrityError as error:
                    raise IntakeConflict(str(error)) from error
                from .followups import admit
                admit(connection, scope, source_id, event, now)
                if _user_principal is not None:
                    text = event.payload.get('text')
                    if event.payload.get('kind') != 'native_user_text' or not isinstance(text, str):
                        raise IntakeConflict('invalid native user event')
                    if memory.native_voice_wrapper(text, event.evidence_ref):
                        inserted += 1
                        continue
                    revision = self._advance_mandate(connection, scope)
                    connection.execute(
                        'INSERT INTO user_intents VALUES (?,?,?,?,?,?,?)',
                        (_id('intent'), scope, text, event.evidence_ref,
                         _user_principal.principal_id, revision, now),
                    )
                inserted += 1
            connection.execute(
                'INSERT INTO source_batches VALUES (?,?,?,?,?,?)',
                (scope, source_id, cursor, previous_cursor, signature, now),
            )
            # Batch rows only guard crash replays of a recent cursor, and each holds two ~40 KB cursors.
            # Rowid order is acceptance order, so checking only the oldest few keeps every poll cheap.
            connection.execute(
                '''DELETE FROM source_batches WHERE accepted_at<? AND rowid IN
                   (SELECT rowid FROM source_batches ORDER BY rowid LIMIT ?)''',
                (now - BATCH_RETENTION_SECONDS, BATCH_PRUNE_PER_ACCEPT),
            )
            connection.execute(
                '''INSERT INTO source_cursors VALUES (?,?,?,?)
                   ON CONFLICT(scope,source_id) DO UPDATE SET cursor=excluded.cursor,updated_at=excluded.updated_at''',
                (scope, source_id, cursor, now),
            )
            if inserted and self.pull_forward:
                connection.execute(
                    'UPDATE responsibilities SET next_run_at=0 WHERE scope=? AND enabled=1', (scope,)
                )
            return inserted

    def record_source_poll(
        self,
        scope: str,
        source_id: str,
        *,
        accepted_events: int = 0,
        error: str | None = None,
        observed_at: float | None = None,
    ) -> None:
        observed_at = time.time() if observed_at is None else observed_at
        with self._transaction() as connection:
            connection.execute(
                '''INSERT INTO source_monitor_status
                   (scope,source_id,last_poll_at,last_success_at,last_error,poll_count,accepted_events)
                   VALUES (?,?,?,?,?,1,?)
                   ON CONFLICT(scope,source_id) DO UPDATE SET
                     last_poll_at=excluded.last_poll_at,
                     last_success_at=CASE WHEN excluded.last_error IS NULL
                                          THEN excluded.last_success_at ELSE last_success_at END,
                     last_error=excluded.last_error,
                     poll_count=poll_count+1,
                     accepted_events=accepted_events+excluded.accepted_events''',
                (scope, source_id, observed_at, observed_at if error is None else None,
                 error, accepted_events),
            )

    def source_polling_state(self, scope, source_id):
        if not source_id.startswith('assistant-worker:'):
            return 'active'
        if not self.connection.execute("SELECT 1 FROM sqlite_master WHERE name='assistant_bindings'").fetchone():
            return 'unknown'
        row = self.connection.execute("SELECT status FROM assistant_bindings WHERE 'assistant-worker:' || conversation_id || ':' || target_id || ':' || generation=? AND conversation_id IN (SELECT conversation_id FROM assistant_conversations WHERE scope=?)", (source_id, scope)).fetchone()
        return 'retired' if row and row['status'] == 'fenced' else 'active' if row else 'unknown'

    def source_statuses(self, scope: str) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(row) | {'polling_state': self.source_polling_state(scope, row['source_id'])} for row in self.connection.execute(
                '''SELECT s.*,c.cursor FROM source_monitor_status s
                   LEFT JOIN source_cursors c ON c.scope=s.scope AND c.source_id=s.source_id
                   WHERE s.scope=? ORDER BY s.source_id''',
                (scope,),
            ).fetchall()]

    def mark_event(self, event_id: str, disposition: str, note: str = '') -> None:
        if disposition not in {'processed', 'rejected'}:
            raise ValueError('disposition must be processed or rejected')
        with self._transaction() as connection:
            cursor = connection.execute(
                'UPDATE source_events SET disposition=?,disposition_note=? WHERE event_id=?',
                (disposition, note, event_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(event_id)

    def pending_events(self, scope: str) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.connection.execute(
                '''SELECT event_id,source_id,item_id,revision,payload,evidence_ref,accepted_at
                   FROM source_events WHERE scope=? AND disposition='pending'
                   ORDER BY accepted_at,event_id''',
                (scope,),
            ).fetchall()
            return [dict(row) | {'payload': _decode(row['payload'])} for row in rows]

    def mandate_revision(self, scope: str) -> int:
        with self.lock:
            row = self.connection.execute('SELECT revision FROM mandates WHERE scope=?', (scope,)).fetchone()
            return row['revision'] if row else 0

    def _advance_mandate(self, connection: sqlite3.Connection, scope: str) -> int:
        connection.execute(
            '''INSERT INTO mandates(scope,revision) VALUES (?,1)
               ON CONFLICT(scope) DO UPDATE SET revision=revision+1''',
            (scope,),
        )
        return connection.execute('SELECT revision FROM mandates WHERE scope=?', (scope,)).fetchone()['revision']

    @staticmethod
    def _require_user(principal: UserPrincipal, scope: str) -> None:
        if not principal.authenticated:
            raise AuthenticationRequired('authenticated user required')
        if scope not in principal.scopes:
            raise ScopeDenied(scope)

    def _record_user_intent_in(self, connection, principal, scope, text, source_ref):
        self._require_user(principal, scope)
        intent_id = _id('intent')
        revision = self._advance_mandate(connection, scope)
        connection.execute('INSERT INTO user_intents VALUES (?,?,?,?,?,?,?)',
                           (intent_id, scope, text, source_ref, principal.principal_id, revision, time.time()))
        return {'intent_id': intent_id, 'mandate_revision': revision, 'text': text}

    def record_user_intent(self, principal: UserPrincipal, scope: str, text: str, source_ref: str) -> dict[str, Any]:
        with self._transaction() as connection:
            return self._record_user_intent_in(connection, principal, scope, text, source_ref)

    def admit_correction(
        self,
        principal: UserPrincipal,
        scope: str,
        key: str,
        value: Any,
        evidence_ref: str,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        self._require_user(principal, scope)
        decision_id = _id('decision')
        with self._transaction() as connection:
            current = connection.execute(
                '''SELECT * FROM decisions
                   WHERE scope=? AND decision_key=? AND superseded_by IS NULL''',
                (scope, key),
            ).fetchone()
            current_revision = current['revision'] if current else 0
            if expected_revision is not None and expected_revision != current_revision:
                raise StaleRevision(f'expected decision revision {expected_revision}, found {current_revision}')
            revision = current_revision + 1
            # The self-reference keeps the new row outside the one-current-row index during the atomic swap.
            placeholder = decision_id if current else None
            connection.execute(
                '''INSERT INTO decisions
                   (decision_id,scope,decision_key,value,revision,authority,evidence_ref,
                    supersedes,superseded_by,created_at)
                   VALUES (?,?,?,?,?,'authenticated_user',?,?,?,?)''',
                (decision_id, scope, key, _json(value), revision, evidence_ref,
                 current['decision_id'] if current else None, placeholder, time.time()),
            )
            if current:
                connection.execute(
                    'UPDATE decisions SET superseded_by=? WHERE decision_id=?',
                    (decision_id, current['decision_id']),
                )
                connection.execute(
                    'UPDATE decisions SET superseded_by=NULL WHERE decision_id=?', (decision_id,)
                )
            mandate_revision = self._advance_mandate(connection, scope)
        return {
            'decision_id': decision_id,
            'scope': scope,
            'key': key,
            'value': value,
            'revision': revision,
            'authority': 'authenticated_user',
            'evidence_ref': evidence_ref,
            'supersedes': current['decision_id'] if current else None,
            'mandate_revision': mandate_revision,
        }

    def decisions(self, scope: str, key: str | None = None, include_history: bool = False) -> list[dict[str, Any]]:
        with self.lock:
            clauses = ['scope=?']
            arguments: list[Any] = [scope]
            if key is not None:
                clauses.append('decision_key=?')
                arguments.append(key)
            if not include_history:
                clauses.append('superseded_by IS NULL')
            rows = self.connection.execute(
                f'''SELECT decision_id,scope,decision_key,value,revision,authority,evidence_ref,
                           supersedes,superseded_by,created_at
                    FROM decisions WHERE {' AND '.join(clauses)}
                    ORDER BY decision_key,revision''',
                arguments,
            ).fetchall()
            return [dict(row) | {'key': row['decision_key'], 'value': _decode(row['value'])} for row in rows]

    def propose_decision(
        self,
        scope: str,
        proposal: DecisionProposal,
        proposer: str,
        task_id: str | None = None,
        status: str = 'pending',
    ) -> str:
        proposal_id = _id('proposal')
        with self._transaction() as connection:
            connection.execute(
                'INSERT INTO decision_proposals VALUES (?,?,?,?,?,?,?,?,?,?)',
                (proposal_id, task_id, scope, proposal.key, _json(proposal.value),
                 proposal.evidence_ref, proposer, proposal.based_on_revision, status, time.time()),
            )
        return proposal_id

    def proposals(self, scope: str) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.connection.execute(
                'SELECT * FROM decision_proposals WHERE scope=? ORDER BY created_at', (scope,)
            ).fetchall()
            return [dict(row) | {'key': row['decision_key'], 'value': _decode(row['value'])} for row in rows]

    def add_commitment(
        self, principal: UserPrincipal, scope: str, text: str, source_ref: str
    ) -> dict[str, Any]:
        self._require_user(principal, scope)
        commitment_id = _id('commitment')
        now = time.time()
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO commitments VALUES (?,?,?,'open',1,?,?,?,?)",
                (commitment_id, scope, text, source_ref, principal.principal_id, now, now),
            )
            self._advance_mandate(connection, scope)
        return {'commitment_id': commitment_id, 'scope': scope, 'text': text, 'status': 'open', 'revision': 1}

    def revise_commitment(self, principal: UserPrincipal, commitment_id: str, text: str,
                          expected_revision: int, source_ref: str) -> dict[str, Any]:
        if not isinstance(text, str) or not text.strip() or len(text) > 500:
            raise ValueError('commitment text must be nonempty and at most 500 characters')
        with self._transaction() as connection:
            row = connection.execute('SELECT * FROM commitments WHERE commitment_id=?', (commitment_id,)).fetchone()
            if not row:
                raise KeyError(commitment_id)
            self._require_user(principal, row['scope'])
            if row['revision'] != expected_revision or row['status'] != 'open':
                raise StaleRevision('commitment revision changed or commitment is closed')
            revision = expected_revision + 1
            connection.execute('UPDATE commitments SET text=?,revision=?,source_ref=?,updated_at=? WHERE commitment_id=?',
                               (text, revision, source_ref, time.time(), commitment_id))
            self._advance_mandate(connection, row['scope'])
        return {'commitment_id': commitment_id, 'scope': row['scope'], 'text': text, 'status': 'open', 'revision': revision}

    def close_commitment(
        self, principal: UserPrincipal, commitment_id: str, expected_revision: int
    ) -> dict[str, Any]:
        with self._transaction() as connection:
            row = connection.execute('SELECT * FROM commitments WHERE commitment_id=?', (commitment_id,)).fetchone()
            if not row:
                raise KeyError(commitment_id)
            self._require_user(principal, row['scope'])
            if row['revision'] != expected_revision:
                raise StaleRevision(f"expected commitment revision {expected_revision}, found {row['revision']}")
            revision = expected_revision + 1
            connection.execute(
                "UPDATE commitments SET status='done',revision=?,updated_at=? WHERE commitment_id=?",
                (revision, time.time(), commitment_id),
            )
            self._advance_mandate(connection, row['scope'])
        return {'commitment_id': commitment_id, 'status': 'done', 'revision': revision}

    def commitments(self, scope: str, open_only: bool = True) -> list[dict[str, Any]]:
        with self.lock:
            query = 'SELECT * FROM commitments WHERE scope=?'
            if open_only:
                query += " AND status='open'"
            query += ' ORDER BY created_at'
            return [dict(row) for row in self.connection.execute(query, (scope,)).fetchall()]

    def register_target(
        self, principal: UserPrincipal, target_id: str, scope: str, exact_identity: str
    ) -> dict[str, Any]:
        self._require_user(principal, scope)
        with self._transaction() as connection:
            current = connection.execute('SELECT * FROM targets WHERE target_id=?', (target_id,)).fetchone()
            if not current:
                generation = 1
                connection.execute(
                    'INSERT INTO targets VALUES (?,?,?,?,1,?)',
                    (target_id, scope, exact_identity, generation, time.time()),
                )
            else:
                if current['scope'] != scope:
                    raise ScopeDenied(scope)
                if current['exact_identity'] == exact_identity and current['active']:
                    generation = current['generation']
                else:
                    generation = current['generation'] + 1
                    connection.execute(
                        'UPDATE targets SET exact_identity=?,generation=?,active=1,updated_at=? WHERE target_id=?',
                        (exact_identity, generation, time.time(), target_id),
                    )
        return {'target_id': target_id, 'scope': scope, 'exact_identity': exact_identity, 'generation': generation}

    def create_task(self, scope: str, role: str, title: str, target_id: str | None = None) -> dict[str, Any]:
        task_id = _id('task')
        now = time.time()
        with self._transaction() as connection:
            mandate_revision = self._mandate_in(connection, scope)
            target_generation = None
            if target_id:
                target = connection.execute(
                    'SELECT scope,active,generation FROM targets WHERE target_id=?', (target_id,)
                ).fetchone()
                if not target or not target['active'] or target['scope'] != scope:
                    raise Fenced('target is not active in task scope')
                target_generation = target['generation']
            connection.execute(
                '''INSERT INTO tasks
                   (task_id,scope,role,title,target_id,target_generation,mandate_revision,
                    owner_generation,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,0,'pending',?,?)''',
                (task_id, scope, role, title, target_id, target_generation, mandate_revision, now, now),
            )
        return self.task(task_id)

    @staticmethod
    def _mandate_in(connection: sqlite3.Connection, scope: str) -> int:
        row = connection.execute('SELECT revision FROM mandates WHERE scope=?', (scope,)).fetchone()
        return row['revision'] if row else 0

    def task(self, task_id: str) -> dict[str, Any]:
        with self.lock:
            row = self.connection.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
            if not row:
                raise KeyError(task_id)
            return dict(row)

    def tasks(self, scope: str) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(row) for row in self.connection.execute(
                'SELECT * FROM tasks WHERE scope=? ORDER BY created_at', (scope,)
            ).fetchall()]

    def claim_task(self, task_id: str, owner_id: str) -> dict[str, Any]:
        with self._transaction() as connection:
            row = connection.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
            if not row:
                raise KeyError(task_id)
            generation = row['owner_generation'] + 1
            connection.execute(
                "UPDATE tasks SET owner_id=?,owner_generation=?,status='running',updated_at=? WHERE task_id=?",
                (owner_id, generation, time.time(), task_id),
            )
        return self.task(task_id)

    def ensure_responsibility(
        self,
        responsibility_id: str,
        scope: str,
        role: str,
        interval_seconds: float,
        next_run_at: float = 0,
    ) -> dict[str, Any]:
        with self._transaction() as connection:
            connection.execute(
                '''INSERT INTO responsibilities VALUES (?,?,?,?,?,1,1,NULL)
                   ON CONFLICT(responsibility_id) DO UPDATE SET
                     interval_seconds=excluded.interval_seconds,
                     next_run_at=MIN(responsibilities.next_run_at,excluded.next_run_at),enabled=1''',
                (responsibility_id, scope, role, interval_seconds, next_run_at),
            )
        with self.lock:
            return dict(self.connection.execute(
                'SELECT * FROM responsibilities WHERE responsibility_id=?', (responsibility_id,)
            ).fetchone())

    def schedule_due(
        self,
        now: float | None = None,
        limit: int = 10,
        *,
        require_events: bool = False,
        event_limit: int = 8,
    ) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        event_limit = max(1, min(event_limit, 64))
        scheduled: list[str] = []
        with self._transaction() as connection:
            due = connection.execute(
                '''SELECT r.* FROM responsibilities r
                   WHERE r.enabled=1 AND r.next_run_at<=?
                     AND NOT EXISTS (
                       SELECT 1 FROM responsibility_runs rr
                       JOIN tasks t ON t.task_id=rr.task_id
                       WHERE rr.responsibility_id=r.responsibility_id AND t.status='running'
                     )
                     AND NOT EXISTS (
                       SELECT 1 FROM responsibility_backoff b
                       WHERE b.responsibility_id=r.responsibility_id AND b.until>?
                     )
                   ORDER BY r.next_run_at,r.responsibility_id LIMIT ?''',
                (now, now, limit),
            ).fetchall()
            for responsibility in due:
                lanes = []
                for direction in ('DESC', 'ASC'):
                    lanes.append(connection.execute(
                        f'''WITH pending AS (
                            SELECT e.*, coalesce(cast(strftime('%s',json_extract(e.payload,'$.timestamp')) AS REAL),
                                                e.accepted_at) AS evidence_time
                            FROM source_events e WHERE e.scope=? AND e.disposition='pending'
                            AND NOT EXISTS (SELECT 1 FROM role_event_consumption c
                              WHERE c.responsibility_id=? AND c.event_id=e.event_id)
                        ), ranked AS (
                            SELECT *, row_number() OVER (PARTITION BY source_id
                              ORDER BY evidence_time {direction},accepted_at {direction},event_id) AS rank
                            FROM pending
                        ) SELECT event_id,length(cast(payload AS BLOB))+512 AS bytes FROM ranked
                          ORDER BY rank, CASE WHEN json_extract(payload,'$.kind')='native_user_text'
                                             THEN 0 ELSE 1 END, evidence_time {direction},event_id LIMIT ?''',
                        (responsibility['scope'], responsibility['responsibility_id'], event_limit),
                    ).fetchall())
                events, selected, used = [], set(), 0
                for pair in zip(*lanes):
                    for event in pair:
                        cost = min(event['bytes'], 24 * 1024)
                        if event['event_id'] in selected or used + cost > 48 * 1024:
                            continue
                        events.append(event); selected.add(event['event_id']); used += cost
                        if len(events) == event_limit:
                            break
                    if len(events) == event_limit:
                        break
                next_run_at = now + responsibility['interval_seconds']
                if require_events and not events:
                    connection.execute(
                        'UPDATE responsibilities SET next_run_at=? WHERE responsibility_id=?',
                        (next_run_at, responsibility['responsibility_id']),
                    )
                    continue
                task_id = _id('task')
                owner_id = f"scheduler:{responsibility['role']}:{task_id}"
                connection.execute(
                    '''INSERT INTO tasks
                       (task_id,scope,role,title,mandate_revision,owner_id,owner_generation,status,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,1,'running',?,?)''',
                    (task_id, responsibility['scope'], responsibility['role'],
                     f"responsibility:{responsibility['responsibility_id']}",
                     self._mandate_in(connection, responsibility['scope']), owner_id, now, now),
                )
                connection.execute(
                    'INSERT INTO responsibility_runs VALUES (?,?,?)',
                    (task_id, responsibility['responsibility_id'], now),
                )
                for position, event in enumerate(events):
                    connection.execute(
                        'INSERT INTO task_source_events VALUES (?,?,?)',
                        (task_id, event['event_id'], position),
                    )
                connection.execute(
                    '''UPDATE responsibilities SET next_run_at=?,version=version+1,last_task_id=?
                       WHERE responsibility_id=?''',
                    (next_run_at, task_id, responsibility['responsibility_id']),
                )
                scheduled.append(task_id)
        return [self.task(task_id) for task_id in scheduled]

    def configure_sweep(self, scope: str, interval_seconds: float, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._transaction() as connection:
            for role in ('awareness', 'task_coordination'):
                responsibility_id = f'monitor:{scope}:{role}'
                connection.execute(
                    '''INSERT INTO responsibilities VALUES (?,?,?,?,?,1,1,NULL)
                       ON CONFLICT(responsibility_id) DO UPDATE SET
                         interval_seconds=excluded.interval_seconds,enabled=1''',
                    (responsibility_id, scope, role, interval_seconds, now + interval_seconds),
                )

    def sweep_due(self, scope: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self.lock:
            rows = self.connection.execute(
                '''SELECT r.responsibility_id,r.next_run_at FROM responsibilities r
                   WHERE r.scope=? AND r.enabled=1 AND r.role IN ('awareness','task_coordination')
                     AND NOT EXISTS (
                       SELECT 1 FROM responsibility_runs rr JOIN tasks t ON t.task_id=rr.task_id
                       WHERE rr.responsibility_id=r.responsibility_id AND t.status='running')''',
                (scope,),
            ).fetchall()
            return len(rows) == 2 and all(row['next_run_at'] <= now for row in rows)

    def pending_sweep_events(self, scope: str) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.connection.execute(
                '''SELECT event_id,source_id,item_id,revision,payload,evidence_ref,accepted_at
                   FROM source_events WHERE scope=? AND disposition='pending'
                   ORDER BY accepted_at DESC,event_id DESC''',
                (scope,),
            ).fetchall()
            return [dict(row) | {'payload': _decode(row['payload'])} for row in rows]

    def advance_sweep(
        self,
        scope: str,
        interval_seconds: float,
        now: float,
        dispositions: Mapping[str, str] | None = None,
    ) -> None:
        with self._transaction() as connection:
            connection.execute(
                '''UPDATE responsibilities SET next_run_at=?,version=version+1
                   WHERE scope=? AND enabled=1 AND role IN ('awareness','task_coordination')''',
                (now + interval_seconds, scope),
            )
            for event_id, note in (dispositions or {}).items():
                connection.execute(
                    "UPDATE source_events SET disposition='processed',disposition_note=? WHERE event_id=? AND disposition='pending'",
                    (note, event_id),
                )

    def schedule_sweep(
        self,
        scope: str,
        event_ids: Iterable[str],
        interval_seconds: float,
        now: float,
    ) -> list[dict[str, Any]]:
        event_ids = tuple(event_ids)
        scheduled = []
        with self._transaction() as connection:
            responsibilities = connection.execute(
                '''SELECT * FROM responsibilities WHERE scope=? AND enabled=1
                   AND role IN ('awareness','task_coordination') ORDER BY role''',
                (scope,),
            ).fetchall()
            if len(responsibilities) != 2 or any(row['next_run_at'] > now for row in responsibilities):
                return []
            for responsibility in responsibilities:
                task_id = _id('task')
                owner_id = f"scheduler:{responsibility['role']}:{task_id}"
                connection.execute(
                    '''INSERT INTO tasks
                       (task_id,scope,role,title,mandate_revision,owner_id,owner_generation,status,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,1,'running',?,?)''',
                    (task_id, scope, responsibility['role'], f"responsibility:{responsibility['responsibility_id']}",
                     self._mandate_in(connection, scope), owner_id, now, now),
                )
                connection.execute('INSERT INTO responsibility_runs VALUES (?,?,?)',
                                   (task_id, responsibility['responsibility_id'], now))
                for position, event_id in enumerate(event_ids):
                    connection.execute('INSERT INTO task_source_events VALUES (?,?,?)',
                                       (task_id, event_id, position))
                connection.execute(
                    '''UPDATE responsibilities SET next_run_at=?,version=version+1,last_task_id=?
                       WHERE responsibility_id=?''',
                    (now + interval_seconds, task_id, responsibility['responsibility_id']),
                )
                scheduled.append(task_id)
        return [self.task(task_id) for task_id in scheduled]

    def mark_sweep_processed(self, dispositions: Mapping[str, str]) -> None:
        with self._transaction() as connection:
            for event_id, note in dispositions.items():
                connection.execute(
                    "UPDATE source_events SET disposition='processed',disposition_note=? WHERE event_id=? AND disposition='pending'",
                    (note, event_id),
                )

    def user_intents(self, scope: str) -> list[dict[str, Any]]:
        with self.lock:
            return [memory.classify_authority(dict(row)) for row in self.connection.execute(
                'SELECT * FROM user_intents WHERE scope=? ORDER BY created_at', (scope,)
            ).fetchall()]

    def role_context(self, task_id: str) -> RoleContext:
        with self.lock:
            task = self.task(task_id)
            run = self.connection.execute(
                'SELECT 1 FROM responsibility_runs WHERE task_id=?', (task_id,)
            ).fetchone()
            if run:
                rows = self.connection.execute(
                    '''SELECT e.rowid AS record_id,e.event_id,e.source_id,e.item_id,e.revision,e.payload,
                              e.evidence_ref,e.accepted_at
                       FROM task_source_events t
                       JOIN source_events e ON e.event_id=t.event_id
                       WHERE t.task_id=? ORDER BY t.position''',
                    (task_id,),
                ).fetchall()
                pending_events = [memory.classify_authority(dict(row) | {'payload': _decode(row['payload'])}) for row in rows]
            else:
                pending_events = self.memory_page(task['scope'], 'pending_events', current_only=True)['records']
            working = memory.working_context(self.connection, task['scope'])
            from .followups import evidence_units, fingerprint, related, unreviewed
            groups = [unreviewed(self.connection, task['scope'], evidence_units([event]))
                      for event in pending_events] if task['role'] == 'awareness' else []
            all_units, versions = [], set()
            for row in zip_longest(*groups):
                for unit in row:
                    if unit is not None and fingerprint(unit) not in versions:
                        versions.add(fingerprint(unit))
                        all_units.append(unit)
            followup_evidence, supplied_refs = [], set()
            for unit in all_units:
                if len(followup_evidence) == 24:
                    break
                if unit['ref'] in supplied_refs or len(_json(followup_evidence+[unit]).encode()) > 48*1024:
                    continue
                followup_evidence.append(unit)
                supplied_refs.add(unit['ref'])
            working['context_window']['followup_evidence'] = {'included': len(followup_evidence), 'total_matching': len(all_units), 'omitted': len(all_units)-len(followup_evidence), 'content_omitted': len(all_units)>len(followup_evidence) or any(unit['content_omitted'] for unit in all_units), 'upstream_content_omitted': sum(unit['content_omitted'] for unit in all_units)}
            candidates, candidate_window = related(self.connection, task['scope'], followup_evidence)
            working['context_window']['followups'] = candidate_window
            event_budget = 24 * 1024
            pending_events = [memory.preview(event, budget=event_budget) for event in pending_events]
            working['context_window']['pending_events'] = {
                'included': len(pending_events),
                'content_omitted': any(event.get('content_omitted') for event in pending_events),
                'coverage': 'Frozen task events only; each oversized event is explicitly previewed.'}
            return RoleContext(
                task_id=task_id,
                scope=task['scope'],
                role=task['role'],
                mandate_revision=task['mandate_revision'],
                user_intents=working['user_intents'],
                decisions=working['decisions'],
                commitments=working['commitments'],
                pending_events=pending_events,
                findings=working['findings'],
                holes=working['holes'],
                context_window=working['context_window'],
                followups=candidates, followup_evidence=followup_evidence,
            )

    def commit_role_result(
        self,
        task_id: str,
        owner_id: str,
        owner_generation: int,
        result: RoleResult,
        *,
        consume_events: bool = False,
        _connection=None,
    ) -> dict[str, Any]:
        now = time.time()
        commit_id = _id('commit')
        with (nullcontext(_connection) if _connection is not None else self._transaction()) as connection:
            task = connection.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
            if not task:
                raise KeyError(task_id)
            current_mandate = self._mandate_in(connection, task['scope'])
            owner_current = task['owner_id'] == owner_id and task['owner_generation'] == owner_generation
            mandate_current = task['mandate_revision'] == current_mandate
            if not owner_current:
                status = 'stale_owner'
            elif not mandate_current:
                status = 'stale_mandate'
            elif result.holes:
                status = 'partial'
            else:
                status = 'complete'
            version = connection.execute(
                'SELECT COALESCE(MAX(version),0)+1 AS version FROM work_commits WHERE task_id=?', (task_id,)
            ).fetchone()['version']
            connection.execute(
                'INSERT INTO work_commits VALUES (?,?,?,?,?,?,?,?,?)',
                (commit_id, task_id, version, owner_id, owner_generation,
                 task['mandate_revision'], status, result.summary, now),
            )
            current = int(status in {'complete', 'partial'})
            source_reconciliation = owner_current and status == 'stale_mandate' and task['role'] == 'awareness'
            source_updates = source_reviews = []
            for finding in result.findings:
                connection.execute(
                    'INSERT INTO findings VALUES (?,?,?,?,?,?,?,?)',
                    (_id('finding'), commit_id, task_id, task['scope'], finding.text,
                     _json(list(finding.evidence_refs)), int(owner_current), now),
                )
            for hole in result.holes:
                connection.execute(
                    'INSERT INTO holes VALUES (?,?,?,?,?,?,?,?)',
                    (_id('hole'), commit_id, task_id, task['scope'], hole.description,
                     _json(list(hole.evidence_refs)), current, now),
                )
            if (current or source_reconciliation) and task['role'] == 'awareness':
                from .followups import apply, mark_reviewed
                review_context = self.role_context(task_id)
                supplied = review_context.followup_evidence
                from .followup_classification import apply as apply_reviews
                source_updates, source_reviews = result.followups, result.followup_reviewed_refs
                if source_reconciliation:
                    from .followups import source_only_reconciliation
                    source_updates, source_reviews = source_only_reconciliation(
                        connection, task['scope'], source_updates, source_reviews, supplied)
                else:
                    apply_reviews(connection, task['scope'], commit_id, result.followup_classifications, review_context.followups, supplied, now)
                apply(connection, task['scope'], commit_id, source_updates, supplied, now)
                mark_reviewed(connection, task['scope'], task_id, source_reviews, supplied, now)
            for proposal in result.proposals:
                connection.execute(
                    'INSERT INTO decision_proposals VALUES (?,?,?,?,?,?,?,?,?,?)',
                    (_id('proposal'), task_id, task['scope'], proposal.key, _json(proposal.value),
                     proposal.evidence_ref, owner_id, proposal.based_on_revision,
                     'pending' if current else 'stale', now),
                )
            if owner_current:
                connection.execute(
                    'UPDATE tasks SET status=?,updated_at=? WHERE task_id=?',
                    (status, now, task_id),
                )
            consumed_events = 0
            if consume_events and (status in {'complete', 'partial'} or source_reconciliation):
                run = connection.execute(
                    'SELECT responsibility_id FROM responsibility_runs WHERE task_id=?', (task_id,)
                ).fetchone()
                if run:
                    connection.execute('DELETE FROM responsibility_backoff WHERE responsibility_id=?', (run['responsibility_id'],))
                    events = connection.execute(
                        'SELECT event_id FROM task_source_events WHERE task_id=? ORDER BY position',
                        (task_id,),
                    ).fetchall()
                    for event in events:
                        if task['role'] == 'awareness':
                            from .followups import evidence_units, unreviewed
                            original = connection.execute('SELECT rowid AS record_id,* FROM source_events WHERE event_id=?', (event['event_id'],)).fetchone()
                            original_units = evidence_units([dict(original)])
                            if source_reconciliation:
                                _, external_refs = source_only_reconciliation(connection, task['scope'], [],
                                    [unit['ref'] for unit in original_units], original_units)
                                if not original_units or len(external_refs) != len(original_units):
                                    continue
                            if unreviewed(connection, task['scope'], original_units):
                                continue
                        cursor = connection.execute(
                            '''INSERT OR IGNORE INTO role_event_consumption
                               (responsibility_id,event_id,task_id,consumed_at) VALUES (?,?,?,?)''',
                            (run['responsibility_id'], event['event_id'], task_id, now),
                        )
                        consumed_events += cursor.rowcount
                        unconsumed = connection.execute(
                            '''SELECT 1 FROM responsibilities r
                               JOIN source_events e ON e.event_id=? AND e.scope=r.scope
                               WHERE r.enabled=1 AND NOT EXISTS (
                                 SELECT 1 FROM role_event_consumption c
                                 WHERE c.responsibility_id=r.responsibility_id
                                   AND c.event_id=e.event_id
                               ) LIMIT 1''',
                            (event['event_id'],),
                        ).fetchone()
                        if not unconsumed:
                            connection.execute(
                                """UPDATE source_events
                                   SET disposition='processed',disposition_note='consumed by enabled roles'
                                   WHERE event_id=?""",
                                (event['event_id'],),
                            )
                    backlog = connection.execute(
                        '''SELECT 1 FROM source_events e WHERE e.scope=? AND e.disposition='pending'
                           AND NOT EXISTS (SELECT 1 FROM role_event_consumption c
                             WHERE c.responsibility_id=? AND c.event_id=e.event_id) LIMIT 1''',
                        (task['scope'], run['responsibility_id']),
                    ).fetchone()
                    if backlog and self.pull_forward:
                        connection.execute('UPDATE responsibilities SET next_run_at=0 WHERE responsibility_id=?',
                                           (run['responsibility_id'],))
        return {
            'commit_id': commit_id,
            'task_id': task_id,
            'version': version,
            'status': status,
            'consumed_events': consumed_events,
            'source_evidence_reconciled': bool(source_reconciliation and (source_updates or source_reviews)),
        }

    def fail_task(
        self, task_id: str, owner_id: str, owner_generation: int, description: str
    ) -> dict[str, Any]:
        outcome = self.commit_role_result(
            task_id,
            owner_id,
            owner_generation,
            RoleResult(summary='Role failed before completing its result.', holes=(Hole(description),)),
        )
        # Back off instead of re-running the same pending events every poll while a provider is down.
        now = time.time()
        with self._transaction() as connection:
            run = connection.execute('SELECT responsibility_id FROM responsibility_runs WHERE task_id=?', (task_id,)).fetchone()
            if run:
                previous = connection.execute('SELECT failures FROM responsibility_backoff WHERE responsibility_id=?',
                                              (run['responsibility_id'],)).fetchone()
                failures = (previous['failures'] if previous else 0) + 1
                connection.execute(
                    '''INSERT INTO responsibility_backoff VALUES (?,?,?,?)
                       ON CONFLICT(responsibility_id) DO UPDATE SET failures=excluded.failures,until=excluded.until,last_error=excluded.last_error''',
                    (run['responsibility_id'], failures, now + min(900, 60 * 2 ** (failures - 1)), description[:300]))
                if self.pull_forward:
                    connection.execute('UPDATE responsibilities SET next_run_at=MIN(next_run_at,?) WHERE responsibility_id=?',
                                       (now + min(900, 60 * 2 ** (failures - 1)), run['responsibility_id']))
        return outcome

    def findings(self, scope: str, include_stale: bool = False) -> list[dict[str, Any]]:
        with self.lock:
            query = '''SELECT f.*,w.mandate_revision,w.status AS work_status FROM findings f
                       JOIN work_commits w ON w.commit_id=f.commit_id WHERE f.scope=?'''
            if not include_stale:
                query += ' AND f.current=1'
            query += ' ORDER BY f.created_at'
            rows = self.connection.execute(query, (scope,)).fetchall()
            return [dict(row) | {'evidence_refs': _decode(row['evidence_refs'])} for row in rows]

    def holes(self, scope: str, include_stale: bool = False) -> list[dict[str, Any]]:
        with self.lock:
            query = 'SELECT * FROM holes WHERE scope=?'
            if not include_stale:
                query += ' AND current=1'
            query += ' ORDER BY created_at'
            rows = self.connection.execute(query, (scope,)).fetchall()
            return [dict(row) | {'evidence_refs': _decode(row['evidence_refs'])} for row in rows]

    def set_grant(
        self,
        principal: UserPrincipal,
        scope: str,
        role: str,
        tool_name: str,
        allowed: bool,
    ) -> dict[str, Any]:
        self._require_user(principal, scope)
        tool = self.tools.get(tool_name)
        if not tool:
            raise KeyError(tool_name)
        with self._transaction() as connection:
            current = connection.execute(
                'SELECT version FROM grants WHERE scope=? AND role=? AND tool_name=?',
                (scope, role, tool_name),
            ).fetchone()
            version = (current['version'] if current else 0) + 1
            connection.execute(
                '''INSERT INTO grants VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(scope,role,tool_name) DO UPDATE SET
                     tool_version=excluded.tool_version,allowed=excluded.allowed,version=excluded.version,
                     principal_id=excluded.principal_id,updated_at=excluded.updated_at''',
                (scope, role, tool_name, tool.version, int(allowed), version,
                 principal.principal_id, time.time()),
            )
        return {'scope': scope, 'role': role, 'tool_name': tool_name, 'allowed': allowed, 'version': version}

    def execute_tool(
        self,
        *,
        operation_id: str,
        task_id: str,
        owner_id: str,
        owner_generation: int,
        tool_name: str,
        arguments: Mapping[str, Any],
        target_id: str | None = None,
        target_generation: int | None = None,
    ) -> dict[str, Any]:
        tool = self.tools.get(tool_name)
        if not tool:
            raise KeyError(tool_name)
        arguments_json = _json(arguments)
        with self.lock:
            existing = self._effect_by_operation(operation_id)
            if existing:
                self._check_same_effect(
                    existing, task_id, owner_id, owner_generation, tool,
                    arguments_json, target_id, target_generation,
                )
                return existing
            with self._transaction() as connection:
                task = connection.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
                if not task:
                    raise KeyError(task_id)
                if task['status'] != 'running':
                    raise Fenced(f"task is {task['status']}")
                if task['owner_id'] != owner_id or task['owner_generation'] != owner_generation:
                    raise Fenced('task owner generation is stale')
                if task['mandate_revision'] != self._mandate_in(connection, task['scope']):
                    raise Fenced('task mandate revision is stale')
                grant = connection.execute(
                    '''SELECT * FROM grants WHERE scope=? AND role=? AND tool_name=?''',
                    (task['scope'], task['role'], tool_name),
                ).fetchone()
                if not grant or not grant['allowed'] or grant['tool_version'] != tool.version:
                    raise GrantDenied(f'{task["role"]} lacks a live grant for {tool_name}@{tool.version}')
                target = None
                if tool.effectful:
                    if not target_id or target_generation is None:
                        raise Fenced('effectful tool requires an exact target generation')
                    target = connection.execute('SELECT * FROM targets WHERE target_id=?', (target_id,)).fetchone()
                    if (not target or not target['active'] or target['scope'] != task['scope'] or
                            target['generation'] != target_generation or task['target_id'] != target_id or
                            task['target_generation'] != target_generation):
                        raise Fenced('target generation is stale or outside the task')
                elif target_id is not None:
                    raise Fenced('read tool does not accept a target')
                if tool.effectful:
                    unresolved = connection.execute(
                        """SELECT operation_id FROM effect_attempts
                           WHERE scope=? AND target_id=? AND effectful=1
                             AND status IN ('attempting','uncertain','partial_success') LIMIT 1""",
                        (task['scope'], target_id),
                    ).fetchone()
                    if unresolved:
                        raise EffectConflict('target has an in-flight or unreconciled effect')
                attempt_id = _id('attempt')
                now = time.time()
                connection.execute(
                    '''INSERT INTO effect_attempts
                       (attempt_id,operation_id,task_id,scope,role,owner_id,owner_generation,
                        mandate_revision,target_id,target_generation,target_identity,tool_name,tool_version,
                        arguments,effectful,status,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'attempting',?,?)''',
                    (attempt_id, operation_id, task_id, task['scope'], task['role'], owner_id,
                     owner_generation, task['mandate_revision'], target_id, target_generation,
                     target['exact_identity'] if target else None, tool_name, tool.version,
                     arguments_json, int(tool.effectful), now, now),
                )
        trusted_target = None if target is None else {
            'target_id': target['target_id'],
            'scope': target['scope'],
            'exact_identity': target['exact_identity'],
            'generation': target['generation'],
        }
        try:
            result = tool.invoke(arguments, target=trusted_target)
            if result.status not in TOOL_STATUSES:
                raise ValueError(f'unknown tool status {result.status}')
        except ConfirmedToolFailure as error:
            result = ToolResult('known_failure', {'error': str(error)})
        except Exception as error:
            self._finish_effect(attempt_id, ToolResult('uncertain', {'error': type(error).__name__}))
            return self._effect_by_operation(operation_id)
        self._finish_effect(attempt_id, result)
        return self._effect_by_operation(operation_id)

    def _finish_effect(self, attempt_id: str, result: ToolResult) -> None:
        now = time.time()
        with self._transaction() as connection:
            connection.execute(
                'UPDATE effect_attempts SET status=?,updated_at=? WHERE attempt_id=?',
                (result.status, now, attempt_id),
            )
            connection.execute(
                'INSERT INTO effect_receipts VALUES (?,?,?,?,?,?)',
                (_id('receipt'), attempt_id, result.status, _json(result.output),
                 _json(list(result.evidence_refs)), now),
            )

    def _effect_by_operation(self, operation_id: str) -> dict[str, Any] | None:
        with self.lock:
            row = self.connection.execute(
                '''SELECT a.*,r.receipt_id,r.status AS receipt_status,r.output,r.evidence_refs
                   FROM effect_attempts a LEFT JOIN effect_receipts r ON r.attempt_id=a.attempt_id
                   WHERE a.operation_id=?''',
                (operation_id,),
            ).fetchone()
            if not row:
                return None
            result = dict(row)
            result['arguments'] = _decode(row['arguments'])
            result['output'] = _decode(row['output']) if row['output'] is not None else None
            result['evidence_refs'] = _decode(row['evidence_refs']) if row['evidence_refs'] is not None else []
            return result

    @staticmethod
    def _check_same_effect(
        existing: Mapping[str, Any],
        task_id: str,
        owner_id: str,
        owner_generation: int,
        tool: Tool,
        arguments_json: str,
        target_id: str | None,
        target_generation: int | None,
    ) -> None:
        if (existing['task_id'] != task_id or existing['owner_id'] != owner_id or
                existing['owner_generation'] != owner_generation or existing['tool_name'] != tool.name or
                existing['tool_version'] != tool.version or _json(existing['arguments']) != arguments_json or
                existing['target_id'] != target_id or existing['target_generation'] != target_generation):
            raise EffectConflict('operation_id was already used for a different invocation')

    def effect(self, operation_id: str) -> dict[str, Any] | None:
        return self._effect_by_operation(operation_id)

    def status(self, scope: str) -> dict[str, Any]:
        with self.lock:
            responsibilities = [memory.preview(dict(row)) for row in self.connection.execute(
                'SELECT * FROM responsibilities WHERE scope=? ORDER BY responsibility_id LIMIT 32', (scope,)
            ).fetchall()]
            role_progress = [dict(row) for row in self.connection.execute(
                '''SELECT r.responsibility_id,r.role,r.next_run_at,r.last_task_id,
                          (SELECT count(*) FROM role_event_consumption c
                           WHERE c.responsibility_id=r.responsibility_id) AS consumed_events,
                          (SELECT count(*) FROM source_events e
                           WHERE e.scope=r.scope AND e.disposition='pending'
                             AND NOT EXISTS (
                               SELECT 1 FROM role_event_consumption c
                               WHERE c.responsibility_id=r.responsibility_id
                                 AND c.event_id=e.event_id
                             )) AS pending_events
                   FROM responsibilities r WHERE r.scope=? ORDER BY r.responsibility_id LIMIT 32''',
                (scope,),
            ).fetchall()]
            task_page = self.memory_page(scope, 'tasks')
            effect_page = self.memory_page(scope, 'effects')
            hole_page = self.memory_page(scope, 'holes', current_only=True)
            sources = []
            for row in self.connection.execute(
                '''SELECT s.*,c.cursor FROM source_monitor_status s LEFT JOIN source_cursors c
                   ON c.scope=s.scope AND c.source_id=s.source_id WHERE s.scope=? ORDER BY s.source_id LIMIT 32''', (scope,)):
                item = dict(row)
                item['polling_state'] = self.source_polling_state(scope, item['source_id'])
                raw = item.pop('cursor')
                try:
                    state = json.loads(raw) if raw else {}
                except (ValueError, TypeError):
                    state = {}
                if not isinstance(state, dict): state = {}
                item['cursor_retained'] = raw is not None
                item['coverage'] = {key: state[key] for key in ('observation_started_at', 'covered_until', 'sessions_discovered', 'record_gap_count', 'calendars_discovered', 'calendars_pending', 'threads_pending', 'document_contents_pending', 'unreadable_file_count', 'coverage_revision') if key in state}
                scan = state.get('scan')
                if scan:
                    item['coverage']['pending_window'] = {key: scan[key] for key in ('start', 'end')}
                for key, label in (('files', 'historical'), ('live_files', 'current')):
                    if isinstance(state.get(key), dict):
                        item['coverage'][label + '_pending_bytes'] = sum(v.get('pending_bytes', 0) for v in state[key].values() if isinstance(v, dict))
                sources.append(memory.preview(item))
            source_total = self.connection.execute('SELECT count(*) FROM source_monitor_status WHERE scope=?', (scope,)).fetchone()[0]
            responsibility_total = self.connection.execute('SELECT count(*) FROM responsibilities WHERE scope=?', (scope,)).fetchone()[0]
            from .supervision import context_projection
            supervision = context_projection(self.connection, scope)
            return {
                'scope': scope,
                'mandate_revision': self.mandate_revision(scope),
                'sources': sources,
                'responsibilities': responsibilities,
                'role_progress': [memory.preview(row) for row in role_progress],
                'tasks': task_page['records'],
                'effects': effect_page['records'],
                'pending_holes': hole_page['records'],
                'supervised_runs': supervision['supervised_runs'],
                'result_inbox': supervision['result_inbox'],
                'context_window': {'tasks': {k:v for k,v in task_page.items() if k != 'records'},
                                   'effects': {k:v for k,v in effect_page.items() if k != 'records'},
                                   'holes': {k:v for k,v in hole_page.items() if k != 'records'},
                                   **supervision['context_window'],
                                   'sources_total': source_total,
                                   'responsibilities_total': responsibility_total},
            }

    def memory_page(self, scope, collection, **arguments):
        with self.lock:
            return memory.page(self.connection, scope, collection, **arguments)

    def memory_record(self, scope, collection, record_id, **arguments):
        with self.lock:
            return memory.record(self.connection, scope, collection, record_id, **arguments)

    def context(self, scope: str) -> dict[str, Any]:
        with self.lock:
            from .supervision import context_projection
            context = memory.working_context(self.connection, scope)
            supervision = context_projection(self.connection, scope)
            context['context_window'].update(supervision.pop('context_window'))
            from .followups import registry
            return {'scope': scope, 'mandate_revision': self.mandate_revision(scope),
                    'followup_registry': registry(self.connection, scope), **context, **supervision}
