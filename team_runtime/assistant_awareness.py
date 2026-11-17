"""Assistant awareness: coverage, bounded synthesis input and attention over TeamRuntime records.

This module is a view/service layer. It reads the runtime-owned tables (sources,
events, intents, decisions, commitments, tasks, supervision) and owns three small
ledger tables in the same SQLite file: worker results, awareness notices and
delivery observations. It never writes runtime-owned tables and never changes user
authority. A process exit is recorded as context, never as a ready result.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from . import memory
from .supervision import context_projection

RESULT_KINDS = ('result', 'blocked', 'progress', 'exit')
IMPORTANCE = ('normal', 'high')
NOTICE_LEVELS = ('nudge', 'context')
NOTICE_STATES = ('pending', 'acknowledged', 'expired', 'superseded')
DELIVERY_OUTCOMES = ('spoken', 'written', 'queued', 'failed', 'uncertain')
DATA_STATES = ('fresh', 'partial', 'stale', 'unavailable', 'unobserved')
TERMINAL_TASK_STATES = {'complete', 'completed', 'done', 'failed', 'cancelled', 'rejected'}
TERMINAL_RUN_STATES = {'blocked', 'review_failed', 'complete'}
COVERAGE_KEYS = ('observation_started_at', 'covered_until', 'sessions_discovered', 'record_gap_count',
                 'calendars_discovered', 'calendars_pending', 'threads_pending', 'document_contents_pending', 'unreadable_file_count',
                 'coverage_revision')
PARTIAL_KEYS = ('record_gap_count', 'calendars_pending', 'threads_pending', 'document_contents_pending', 'unreadable_file_count',
                'pending_window', 'historical_pending_bytes', 'current_pending_bytes')
DEFAULT_FRESHNESS_SECONDS = 600
DEFAULT_NOTICE_TTL_SECONDS = 6 * 3600
DEFAULT_BACKLOG_THRESHOLD = 50
SYNTHESIS_MAX_BYTES = 48 * 1024
LIMITATIONS = (
    'Bounded view over durable records. Absence of evidence is not evidence of completion.',
    'Source freshness describes the last successful poll, not completeness of the source.',
    'Worker results are evidence reported by the worker; they are not independently verified here.',
    'Process exit is never treated as a result; readiness requires evidence references.',
)


class ReadOnlyLedger(RuntimeError):
    pass


class ResultConflict(ValueError):
    pass


def install_schema(connection: sqlite3.Connection) -> None:
    connection.executescript('''
        CREATE TABLE IF NOT EXISTS awareness_results (
            result_id TEXT PRIMARY KEY,
            scope TEXT NOT NULL,
            worker_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            summary TEXT NOT NULL,
            evidence_refs TEXT NOT NULL,
            related_refs TEXT NOT NULL,
            links TEXT NOT NULL,
            classification TEXT NOT NULL,
            reason TEXT NOT NULL,
            importance TEXT NOT NULL,
            topic_key TEXT NOT NULL,
            mandate_revision INTEGER NOT NULL,
            observed_at REAL NOT NULL,
            recorded_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS awareness_results_scope
            ON awareness_results(scope, recorded_at DESC);
        CREATE TABLE IF NOT EXISTS awareness_notices (
            notice_id TEXT PRIMARY KEY,
            scope TEXT NOT NULL,
            level TEXT NOT NULL CHECK (level IN ('nudge','context')),
            kind TEXT NOT NULL,
            topic_key TEXT NOT NULL,
            result_id TEXT,
            summary TEXT NOT NULL,
            evidence_refs TEXT NOT NULL,
            links TEXT NOT NULL,
            mandate_revision INTEGER NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending','acknowledged','expired','superseded')),
            acknowledged_at REAL,
            acknowledged_by TEXT,
            acknowledgment_ref TEXT
        );
        CREATE INDEX IF NOT EXISTS awareness_notices_scope
            ON awareness_notices(scope, status, created_at);
        CREATE TABLE IF NOT EXISTS awareness_deliveries (
            delivery_id TEXT PRIMARY KEY,
            notice_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            outcome TEXT NOT NULL,
            note TEXT NOT NULL,
            recorded_at REAL NOT NULL,
            FOREIGN KEY (notice_id) REFERENCES awareness_notices(notice_id)
        );
    ''')


@dataclass(frozen=True)
class WorkerResult:
    """Evidence reported about an exact worker. ``result_id`` is the idempotency key."""

    result_id: str
    worker_id: str
    kind: str
    summary: str
    evidence_refs: Sequence[str] = ()
    related_refs: Sequence[str] = ()
    observed_at: float | None = None
    topic_key: str | None = None
    importance: str = 'normal'


def _text(value: Any, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f'{name} must be a non-empty string of at most {limit} characters')
    return value


def _refs(value: Any, name: str) -> list[str]:
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise ValueError(f'{name} must be a sequence of strings')
    refs = list(value)
    if len(refs) > 32 or any(not isinstance(ref, str) or not ref or len(ref) > 1000 for ref in refs):
        raise ValueError(f'{name} must contain at most 32 non-empty strings')
    return refs


def _decode_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    value = dict(row)
    for key in ('evidence_refs', 'related_refs', 'links'):
        if key in value and isinstance(value[key], str):
            value[key] = json.loads(value[key])
    return value


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:32]


def coverage_limits(raw_cursor: str | None) -> dict[str, Any]:
    """Bounded coverage limits retained in a source cursor, as ``TeamRuntime.status`` reports them."""
    try:
        state = json.loads(raw_cursor) if raw_cursor else {}
    except (ValueError, TypeError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    limits = {key: state[key] for key in COVERAGE_KEYS if key in state}
    scan = state.get('scan')
    if isinstance(scan, dict) and {'start', 'end'} <= set(scan):
        limits['pending_window'] = {'start': scan['start'], 'end': scan['end']}
    for key, label in (('files', 'historical'), ('live_files', 'current')):
        if isinstance(state.get(key), dict):
            limits[label + '_pending_bytes'] = sum(
                item.get('pending_bytes', 0) for item in state[key].values() if isinstance(item, dict)
            )
    return limits


def _is_partial(limits: dict[str, Any]) -> bool:
    for key in PARTIAL_KEYS:
        value = limits.get(key)
        if isinstance(value, dict) or (isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0):
            return True
    return False


class AwarenessService:
    """Coverage, bounded synthesis input and attention over one scope of a TeamRuntime database.

    Construct with a live ``TeamRuntime`` (shares its lock and connection) or with
    ``path`` for another process. ``read_only=True`` opens the file read-only;
    coverage and views work, ledger writes raise ``ReadOnlyLedger``.
    """

    def __init__(
        self,
        runtime: Any | None = None,
        *,
        scope: str,
        path: str | Path | None = None,
        read_only: bool = False,
        clock: Callable[[], float] = time.time,
        freshness_seconds: float = DEFAULT_FRESHNESS_SECONDS,
        notice_ttl_seconds: float = DEFAULT_NOTICE_TTL_SECONDS,
        backlog_threshold: int = DEFAULT_BACKLOG_THRESHOLD,
        expected_sources: Sequence[str] = (),
    ):
        if not isinstance(scope, str) or not scope.strip():
            raise ValueError('scope must be a non-empty string')
        if (runtime is None) == (path is None):
            raise ValueError('provide exactly one of runtime or path')
        if freshness_seconds <= 0 or notice_ttl_seconds <= 0:
            raise ValueError('freshness and notice TTL must be positive')
        self.scope = scope
        self.clock = clock
        self.freshness_seconds = float(freshness_seconds)
        self.notice_ttl_seconds = float(notice_ttl_seconds)
        self.backlog_threshold = int(backlog_threshold)
        self.expected_sources = tuple(expected_sources)
        self.read_only = bool(read_only)
        self._runtime = runtime
        self._owned: sqlite3.Connection | None = None
        if runtime is not None:
            self._connection = runtime.connection
            self._lock = runtime.lock
            if not self.read_only:
                with self._transaction() as connection:
                    install_schema(connection)
        else:
            resolved = Path(path).resolve()
            if not resolved.is_file():
                raise FileNotFoundError(resolved)
            mode = 'ro' if self.read_only else 'rw'
            connection = sqlite3.connect(resolved.as_uri() + f'?mode={mode}', uri=True, timeout=5,
                                         check_same_thread=False)
            connection.row_factory = sqlite3.Row
            self._owned = connection
            self._connection = connection
            self._lock = threading.RLock()
            if not self.read_only:
                connection.execute('PRAGMA journal_mode=WAL')
                connection.execute('PRAGMA synchronous=FULL')
                with self._transaction() as transaction:
                    install_schema(transaction)

    def close(self) -> None:
        if self._owned is not None:
            self._owned.close()
            self._owned = None

    @contextmanager
    def _transaction(self):
        if self.read_only:
            raise ReadOnlyLedger('awareness ledger opened read-only')
        if self._runtime is not None:
            with self._runtime._transaction() as connection:
                yield connection
            return
        with self._lock:
            self._connection.execute('BEGIN IMMEDIATE')
            try:
                yield self._connection
            except BaseException:
                self._connection.rollback()
                raise
            else:
                self._connection.commit()

    def _now(self, now: float | None) -> float:
        return float(self.clock() if now is None else now)

    def _has_table(self, name: str) -> bool:
        row = self._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        return row is not None

    def mandate_revision(self) -> int:
        with self._lock:
            row = self._connection.execute('SELECT revision FROM mandates WHERE scope=?', (self.scope,)).fetchone()
            return int(row['revision']) if row else 0

    # ----- coverage -------------------------------------------------------------------------

    def source_coverage(self, now: float | None = None) -> list[dict[str, Any]]:
        """Per-source data freshness. States: fresh, partial, stale, unavailable, unobserved."""
        now = self._now(now)
        with self._lock:
            rows = self._connection.execute(
                '''SELECT s.source_id,s.last_poll_at,s.last_success_at,s.last_error,s.poll_count,
                          s.accepted_events,c.cursor
                   FROM source_monitor_status s
                   LEFT JOIN source_cursors c ON c.scope=s.scope AND c.source_id=s.source_id
                   WHERE s.scope=? ORDER BY s.source_id''',
                (self.scope,),
            ).fetchall()
            pending = dict(self._connection.execute(
                '''SELECT source_id,count(*) FROM source_events
                   WHERE scope=? AND disposition='pending' GROUP BY source_id''',
                (self.scope,),
            ).fetchall())
        coverage = []
        seen = set()
        for row in rows:
            seen.add(row['source_id'])
            limits = coverage_limits(row['cursor'])
            success_age = None if row['last_success_at'] is None else max(0.0, now - row['last_success_at'])
            poll_age = max(0.0, now - row['last_poll_at'])
            if row['last_error'] or row['last_success_at'] is None:
                state = 'unavailable'
            elif success_age > self.freshness_seconds:
                state = 'stale'
            elif _is_partial(limits):
                state = 'partial'
            else:
                state = 'fresh'
            coverage.append({
                'source_id': row['source_id'],
                'data_state': state,
                'last_poll_at': row['last_poll_at'],
                'poll_age_seconds': round(poll_age, 1),
                'last_success_at': row['last_success_at'],
                'success_age_seconds': None if success_age is None else round(success_age, 1),
                'last_error': row['last_error'],
                'cursor_retained': row['cursor'] is not None,
                'poll_count': row['poll_count'],
                'accepted_events': row['accepted_events'],
                'pending_events': int(pending.get(row['source_id'], 0)),
                'limits': limits,
            })
        for source_id in self.expected_sources:
            if source_id not in seen:
                coverage.append({
                    'source_id': source_id, 'data_state': 'unobserved', 'last_poll_at': None,
                    'poll_age_seconds': None, 'last_success_at': None, 'success_age_seconds': None,
                    'last_error': None, 'cursor_retained': False, 'poll_count': 0,
                    'accepted_events': 0, 'pending_events': 0, 'limits': {},
                })
        return coverage

    def gaps(self, now: float | None = None, coverage: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """Explicit coverage and analysis gaps. Each gap names its source and what is missing."""
        now = self._now(now)
        coverage = self.source_coverage(now) if coverage is None else coverage
        gaps: list[dict[str, Any]] = []
        for item in coverage:
            state = item['data_state']
            if state == 'unavailable':
                detail = item['last_error'] or 'no successful poll recorded'
                gaps.append({'kind': 'unavailable', 'source_id': item['source_id'],
                             'since': item['last_success_at'], 'detail': detail,
                             'cursor_retained': item['cursor_retained']})
            elif state == 'stale':
                gaps.append({'kind': 'stale', 'source_id': item['source_id'], 'since': item['last_success_at'],
                             'detail': f"last success {int(item['success_age_seconds'])}s ago; "
                                       f"freshness bound {int(self.freshness_seconds)}s"})
            elif state == 'partial':
                gaps.append({'kind': 'partial', 'source_id': item['source_id'], 'since': item['last_success_at'],
                             'detail': json.dumps(item['limits'], sort_keys=True)[:400]})
            elif state == 'unobserved':
                gaps.append({'kind': 'unobserved', 'source_id': item['source_id'], 'since': None,
                             'detail': 'configured source has never reported a poll'})
            if item['pending_events'] >= self.backlog_threshold:
                gaps.append({'kind': 'backlog', 'source_id': item['source_id'], 'since': None,
                             'detail': f"{item['pending_events']} accepted events not yet analysed"})
        with self._lock:
            responsibilities = self._connection.execute(
                'SELECT responsibility_id,role,interval_seconds,next_run_at,enabled FROM responsibilities WHERE scope=?',
                (self.scope,),
            ).fetchall()
            failure = self._connection.execute(
                '''SELECT description,created_at FROM holes WHERE scope=? AND current=1
                   AND description LIKE '%provider failed:%' ORDER BY created_at DESC LIMIT 1''',
                (self.scope,),
            ).fetchone()
        for row in responsibilities:
            overdue = now - row['next_run_at']
            if row['enabled'] and overdue > 3 * max(row['interval_seconds'], 1):
                gaps.append({'kind': 'analysis_stalled', 'source_id': row['responsibility_id'], 'since': row['next_run_at'],
                             'detail': f"{row['role']} responsibility due {int(overdue)}s ago has not run"})
        if failure:
            gaps.append({'kind': 'analysis_failure', 'source_id': None, 'since': failure['created_at'],
                         'detail': failure['description'][:200]})
        return gaps

    # ----- worker results and reconciliation ----------------------------------------------

    def _links(self, connection: sqlite3.Connection, result: WorkerResult, mandate: int) -> list[dict[str, Any]]:
        links: list[dict[str, Any]] = []
        for row in connection.execute(
            'SELECT task_id,title,status FROM tasks WHERE scope=? AND owner_id=? ORDER BY created_at',
            (self.scope, result.worker_id),
        ):
            links.append({'type': 'task', 'id': row['task_id'], 'status': row['status'],
                          'current': row['status'] not in TERMINAL_TASK_STATES, 'via': 'owner_id'})
        if self._has_table('supervised_runs'):
            row = connection.execute(
                'SELECT supervision_id,status,attention FROM supervised_runs WHERE scope=? AND run_id=?',
                (self.scope, result.worker_id),
            ).fetchone()
            if row:
                links.append({'type': 'supervised_run', 'id': row['supervision_id'], 'status': row['status'],
                              'current': row['status'] not in TERMINAL_RUN_STATES, 'via': 'run_id'})
        for ref in result.related_refs:
            if ref.startswith('commitment_'):
                row = connection.execute(
                    'SELECT commitment_id,status FROM commitments WHERE scope=? AND commitment_id=?', (self.scope, ref)
                ).fetchone()
                if row:
                    links.append({'type': 'commitment', 'id': ref, 'status': row['status'],
                                  'current': row['status'] == 'open', 'via': 'related_ref'})
                    continue
            elif ref.startswith('task_'):
                row = connection.execute(
                    'SELECT task_id,status FROM tasks WHERE scope=? AND task_id=?', (self.scope, ref)
                ).fetchone()
                if row:
                    links.append({'type': 'task', 'id': ref, 'status': row['status'],
                                  'current': row['status'] not in TERMINAL_TASK_STATES, 'via': 'related_ref'})
                    continue
            elif ref.startswith('intent_'):
                row = connection.execute(
                    'SELECT intent_id,mandate_revision FROM user_intents WHERE scope=? AND intent_id=?', (self.scope, ref)
                ).fetchone()
                if row:
                    links.append({'type': 'user_intent', 'id': ref, 'status': f"mandate {row['mandate_revision']}",
                                  'current': row['mandate_revision'] == mandate, 'via': 'related_ref'})
                    continue
            links.append({'type': 'unresolved', 'id': ref, 'status': 'not found in scope', 'current': False,
                          'via': 'related_ref'})
        return links

    @staticmethod
    def classify(result: WorkerResult, links: list[dict[str, Any]]) -> tuple[str, str]:
        """Deterministic attention level: ('nudge'|'context', reason)."""
        if result.kind == 'exit':
            return 'context', 'process exit is not a result; readiness unknown until evidence arrives'
        if result.kind == 'progress':
            return 'context', 'progress update; no decision required'
        if not result.evidence_refs:
            return 'context', 'reported without evidence references; not presented as a ready result'
        if any(link['current'] for link in links):
            return 'nudge', 'linked to current task, commitment, supervised run or instruction'
        if result.importance == 'high':
            return 'nudge', 'marked high importance by the reporting gateway'
        return 'context', 'no current task, commitment or instruction references this result'

    def observe_worker_result(self, result: WorkerResult, now: float | None = None) -> dict[str, Any]:
        """Durably record a worker result once, reconcile it with current context, and classify attention.

        Replaying the same ``result_id`` returns the stored record and never creates a second notice.
        """
        if not isinstance(result, WorkerResult):
            raise TypeError('expected WorkerResult')
        if result.kind not in RESULT_KINDS:
            raise ValueError(f'kind must be one of {RESULT_KINDS}')
        if result.importance not in IMPORTANCE:
            raise ValueError(f'importance must be one of {IMPORTANCE}')
        result_id = _text(result.result_id, 'result_id', 200)
        worker_id = _text(result.worker_id, 'worker_id', 200)
        summary = _text(result.summary, 'summary', 4000)
        evidence_refs = _refs(result.evidence_refs, 'evidence_refs')
        related_refs = _refs(result.related_refs, 'related_refs')
        topic_key = result.topic_key if result.topic_key else f'worker:{worker_id}'
        topic_key = _text(topic_key, 'topic_key', 200)
        now = self._now(now)
        observed_at = now if result.observed_at is None else float(result.observed_at)
        with self._transaction() as connection:
            existing = connection.execute(
                'SELECT * FROM awareness_results WHERE result_id=?', (result_id,)
            ).fetchone()
            if existing:
                stored = _decode_row(existing)
                if (stored['scope'], stored['worker_id'], stored['kind'], stored['summary'],
                        stored['evidence_refs']) != (self.scope, worker_id, result.kind, summary, evidence_refs):
                    raise ResultConflict(f'result {result_id} was already recorded with different content')
                notice = _decode_row(connection.execute(
                    'SELECT * FROM awareness_notices WHERE result_id=?', (result_id,)
                ).fetchone())
                return {'result': stored, 'notice': notice, 'links': stored['links'],
                        'classification': stored['classification'], 'reason': stored['reason'], 'replayed': True}
            mandate = int((connection.execute('SELECT revision FROM mandates WHERE scope=?', (self.scope,)).fetchone()
                           or {'revision': 0})['revision'])
            links = self._links(connection, result, mandate)
            level, reason = self.classify(result, links)
            connection.execute(
                'INSERT INTO awareness_results VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (result_id, self.scope, worker_id, result.kind, summary, json.dumps(evidence_refs),
                 json.dumps(related_refs), json.dumps(links), level, reason, result.importance, topic_key,
                 mandate, observed_at, now),
            )
            notice_id = 'awareness_' + _digest(self.scope, 'worker_' + result.kind, topic_key, result_id)
            if level == 'nudge':
                connection.execute(
                    '''UPDATE awareness_notices SET status='superseded'
                       WHERE scope=? AND topic_key=? AND status='pending' AND level='nudge' AND notice_id!=?''',
                    (self.scope, topic_key, notice_id),
                )
            connection.execute(
                '''INSERT OR IGNORE INTO awareness_notices
                   (notice_id,scope,level,kind,topic_key,result_id,summary,evidence_refs,links,mandate_revision,
                    created_at,expires_at,status)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pending')''',
                (notice_id, self.scope, level, 'worker_' + result.kind, topic_key, result_id, summary,
                 json.dumps(evidence_refs), json.dumps(links), mandate, now, now + self.notice_ttl_seconds),
            )
            stored = _decode_row(connection.execute(
                'SELECT * FROM awareness_results WHERE result_id=?', (result_id,)
            ).fetchone())
            notice = _decode_row(connection.execute(
                'SELECT * FROM awareness_notices WHERE notice_id=?', (notice_id,)
            ).fetchone())
        return {'result': stored, 'notice': notice, 'links': links, 'classification': level,
                'reason': reason, 'replayed': False}

    def worker_results(self, limit: int = 8) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                'SELECT * FROM awareness_results WHERE scope=? ORDER BY recorded_at DESC,result_id LIMIT ?',
                (self.scope, max(1, min(int(limit), 64))),
            ).fetchall()
        return [_decode_row(row) for row in rows]

    # ----- notices ------------------------------------------------------------------------

    def refresh_coverage_notices(self, now: float | None = None, *, min_outage_seconds: float = 3600) -> list[dict[str, Any]]:
        """One quiet context notice per source outage; recovery supersedes it. Never a user nudge."""
        now = self._now(now)
        coverage = self.source_coverage(now)
        created = []
        with self._transaction() as connection:
            mandate = int((connection.execute('SELECT revision FROM mandates WHERE scope=?', (self.scope,)).fetchone()
                           or {'revision': 0})['revision'])
            for item in coverage:
                topic = f"coverage:{item['source_id']}"
                outage = item['success_age_seconds']
                failing = item['data_state'] in {'unavailable', 'stale'} and (outage is None or outage >= min_outage_seconds)
                if not failing:
                    connection.execute(
                        '''UPDATE awareness_notices SET status='superseded'
                           WHERE scope=? AND topic_key=? AND status='pending' ''',
                        (self.scope, topic),
                    )
                    continue
                notice_id = 'awareness_' + _digest(self.scope, 'coverage_gap', item['source_id'], item['last_success_at'])
                summary = (f"Source {item['source_id']} is {item['data_state']}: "
                           + (item['last_error'] or f"no successful poll for {int(outage or 0)}s")
                           + ('; cursor retained' if item['cursor_retained'] else '; no cursor'))
                inserted = connection.execute(
                    '''INSERT OR IGNORE INTO awareness_notices
                       (notice_id,scope,level,kind,topic_key,result_id,summary,evidence_refs,links,mandate_revision,
                        created_at,expires_at,status)
                       VALUES (?,?,'context','coverage_gap',?,NULL,?,?,?,?,?,?,'pending')''',
                    (notice_id, self.scope, topic, summary[:1200], json.dumps([f"source-status:{self.scope}:{item['source_id']}"]),
                     json.dumps([]), mandate, now, now + self.notice_ttl_seconds),
                ).rowcount
                if inserted:
                    created.append(_decode_row(connection.execute(
                        'SELECT * FROM awareness_notices WHERE notice_id=?', (notice_id,)
                    ).fetchone()))
        return created

    def _expire(self, now: float) -> None:
        if self.read_only:
            return
        with self._transaction() as connection:
            connection.execute(
                "UPDATE awareness_notices SET status='expired' WHERE scope=? AND status='pending' AND expires_at<=?",
                (self.scope, now),
            )

    def pending_notices(self, now: float | None = None, *, limit: int = 16) -> list[dict[str, Any]]:
        """Pending, unexpired notices with ``basis_current`` (mandate unchanged since creation)."""
        now = self._now(now)
        self._expire(now)
        mandate = self.mandate_revision()
        with self._lock:
            rows = self._connection.execute(
                '''SELECT n.*,(SELECT count(*) FROM awareness_deliveries d WHERE d.notice_id=n.notice_id) AS deliveries
                   FROM awareness_notices n WHERE n.scope=? AND n.status='pending' AND n.expires_at>?
                   ORDER BY CASE n.level WHEN 'nudge' THEN 0 ELSE 1 END, n.created_at LIMIT ?''',
                (self.scope, now, max(1, min(int(limit), 64))),
            ).fetchall()
        notices = []
        for row in rows:
            item = _decode_row(row)
            item['basis_current'] = item['mandate_revision'] == mandate
            notices.append(item)
        return notices

    def notice(self, notice_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                'SELECT * FROM awareness_notices WHERE notice_id=? AND scope=?', (notice_id, self.scope)
            ).fetchone()
        return _decode_row(row)

    def acknowledge(self, notice_id: str, by: str, evidence_ref: str = '', now: float | None = None) -> dict[str, Any]:
        """Mark a notice acknowledged by an explicit actor. Delivery alone never acknowledges."""
        notice_id = _text(notice_id, 'notice_id', 200)
        by = _text(by, 'acknowledging actor', 200)
        now = self._now(now)
        with self._transaction() as connection:
            row = connection.execute(
                'SELECT * FROM awareness_notices WHERE notice_id=? AND scope=?', (notice_id, self.scope)
            ).fetchone()
            if row is None:
                raise KeyError(notice_id)
            if row['status'] != 'acknowledged':
                connection.execute(
                    '''UPDATE awareness_notices SET status='acknowledged',acknowledged_at=?,acknowledged_by=?,
                       acknowledgment_ref=? WHERE notice_id=?''',
                    (now, by, evidence_ref[:1000], notice_id),
                )
            updated = connection.execute('SELECT * FROM awareness_notices WHERE notice_id=?', (notice_id,)).fetchone()
        return _decode_row(updated)

    def record_delivery(self, notice_id: str, channel: str, outcome: str, note: str = '', now: float | None = None) -> dict[str, Any]:
        """Record that a notice was spoken/written/queued. This is an observation, not acknowledgment."""
        notice_id = _text(notice_id, 'notice_id', 200)
        channel = _text(channel, 'channel', 100)
        if outcome not in DELIVERY_OUTCOMES:
            raise ValueError(f'outcome must be one of {DELIVERY_OUTCOMES}')
        now = self._now(now)
        with self._transaction() as connection:
            row = connection.execute(
                'SELECT status FROM awareness_notices WHERE notice_id=? AND scope=?', (notice_id, self.scope)
            ).fetchone()
            if row is None:
                raise KeyError(notice_id)
            delivery_id = 'delivery_' + _digest(notice_id, channel, outcome, now)
            connection.execute(
                'INSERT INTO awareness_deliveries VALUES (?,?,?,?,?,?)',
                (delivery_id, notice_id, channel, outcome, note[:1000], now),
            )
            count = connection.execute(
                'SELECT count(*) FROM awareness_deliveries WHERE notice_id=?', (notice_id,)
            ).fetchone()[0]
        return {'notice_id': notice_id, 'delivery_id': delivery_id, 'status': row['status'],
                'deliveries': count, 'acknowledged': row['status'] == 'acknowledged'}

    # ----- views ----------------------------------------------------------------------------

    def attention_view(self, now: float | None = None) -> dict[str, Any]:
        """Nudges versus quiet context updates, with coverage summary and explicit gaps."""
        now = self._now(now)
        coverage = self.source_coverage(now)
        gaps = self.gaps(now, coverage)
        pending = self.pending_notices(now, limit=64)
        nudges = [n for n in pending if n['level'] == 'nudge' and n['basis_current']]
        stale_basis = [n for n in pending if n['level'] == 'nudge' and not n['basis_current']]
        context_updates = [n for n in pending if n['level'] == 'context']
        states = {state: 0 for state in DATA_STATES}
        for item in coverage:
            states[item['data_state']] += 1
        return {
            'scope': self.scope, 'now': now, 'mandate_revision': self.mandate_revision(),
            'nudges': nudges[:8], 'context_updates': context_updates[:8], 'stale_basis': stale_basis[:8],
            'counts': {'nudges': len(nudges), 'context_updates': len(context_updates), 'stale_basis': len(stale_basis)},
            'coverage': {'states': states, 'sources': len(coverage),
                         'pending_events': sum(item['pending_events'] for item in coverage)},
            'gaps': gaps[:16], 'gap_total': len(gaps),
            'limitations': list(LIMITATIONS),
        }

    def synthesis_input(self, now: float | None = None, *, max_bytes: int = SYNTHESIS_MAX_BYTES) -> dict[str, Any]:
        """Bounded input for a backing/reasoning role. Originals stay in SQLite; omissions are counted."""
        now = self._now(now)
        with self._lock:
            working = memory.working_context(self._connection, self.scope)
            supervision = context_projection(self._connection, self.scope) if self._has_table('supervised_runs') else {
                'supervised_runs': [], 'result_inbox': [], 'context_window': {}}
        coverage = self.source_coverage(now)
        gaps = self.gaps(now, coverage)
        pending = self.pending_notices(now)
        context_window = dict(working.pop('context_window'))
        context_window.update(supervision.pop('context_window'))
        result = {
            'scope': self.scope, 'now': now, 'mandate_revision': self.mandate_revision(),
            'authority': 'user_intents, decisions and commitments are user authority; everything else is evidence',
            **working,
            'supervised_runs': supervision['supervised_runs'], 'result_inbox': supervision['result_inbox'],
            'worker_results': self.worker_results(8),
            'pending_notices': pending[:8],
            'coverage': [{k: v for k, v in item.items() if k != 'limits'} | {'limits': item['limits']} for item in coverage[:32]],
            'gaps': gaps[:16],
            'context_window': context_window | {'coverage_total': len(coverage), 'gap_total': len(gaps),
                                                'notices_total': len(pending)},
            'omitted': {},
            'limitations': list(LIMITATIONS),
        }
        for collection in ('pending_events', 'findings', 'holes', 'worker_results', 'supervised_runs', 'result_inbox'):
            if len(json.dumps(result, ensure_ascii=False).encode()) <= max_bytes:
                break
            if result.get(collection):
                result['omitted'][collection] = len(result[collection])
                result[collection] = []
        if len(json.dumps(result, ensure_ascii=False).encode()) > max_bytes:
            for item in result['coverage']:
                item['limits'] = {}
            result['omitted']['coverage_limits'] = len(result['coverage'])
        return result


# ----- operational inventory ---------------------------------------------------------------

def serve_processes(proc_root: str | Path = '/proc') -> dict[str, list[int]]:
    """Map monitor config paths to PIDs of ``python -m team_runtime serve`` processes (read-only /proc scan)."""
    found: dict[str, list[int]] = {}
    root = Path(proc_root)
    try:
        entries = os.listdir(root)
    except OSError:
        return found
    for name in entries:
        if not name.isdigit():
            continue
        try:
            with open(root / name / 'cmdline', 'rb') as stream:
                parts = stream.read(16384).split(b'\0')
        except OSError:
            continue
        arguments = [part.decode('utf-8', 'replace') for part in parts if part]
        if 'team_runtime' in arguments and 'serve' in arguments and '--config' in arguments:
            index = arguments.index('--config')
            if index + 1 < len(arguments):
                found.setdefault(str(Path(arguments[index + 1]).resolve()), []).append(int(name))
    return found


def operational_inventory(
    config_paths: Sequence[str | Path],
    now: float | None = None,
    *,
    processes: dict[str, list[int]] | None = None,
    freshness_seconds: float = DEFAULT_FRESHNESS_SECONDS,
) -> dict[str, Any]:
    """Read-only inventory: data freshness per configured monitor, separately from process liveness."""
    now = time.time() if now is None else now
    processes = serve_processes() if processes is None else processes
    services = []
    for raw in config_paths:
        config_path = Path(raw).resolve()
        entry: dict[str, Any] = {'config': str(config_path)}
        try:
            config = json.loads(config_path.read_text())
            scope = config['scope']
            db = Path(config['db'])
            if not db.is_absolute():
                db = config_path.parent / db
            expected = [item.get('id') for item in config.get('sources', []) if isinstance(item.get('id'), str)]
            entry.update(scope=scope, database=str(db.resolve()),
                         configured_sources=[{'id': item.get('id'), 'kind': item.get('kind')} for item in config.get('sources', [])])
        except (OSError, ValueError, KeyError, TypeError) as error:
            entry.update(scope=None, config_error=type(error).__name__, process={'alive': False, 'pids': []},
                         data_freshness={'availability': 'unavailable'})
            services.append(entry)
            continue
        pids = processes.get(str(config_path), [])
        entry['process'] = {'alive': bool(pids), 'pids': sorted(pids),
                            'meaning': 'a live process does not prove fresh data; see data_freshness'}
        try:
            service = AwarenessService(scope=scope, path=db, read_only=True, clock=lambda: now,
                                       freshness_seconds=freshness_seconds, expected_sources=expected)
            try:
                coverage = service.source_coverage(now)
                gaps = service.gaps(now, coverage)
                states = {state: 0 for state in DATA_STATES}
                for item in coverage:
                    states[item['data_state']] += 1
                entry['data_freshness'] = {
                    'availability': 'available', 'states': states,
                    'pending_events': sum(item['pending_events'] for item in coverage),
                    'sources': [{k: v for k, v in item.items() if k != 'limits'} for item in coverage],
                    'gaps': gaps,
                }
            finally:
                service.close()
        except (OSError, sqlite3.Error, ValueError) as error:
            entry['data_freshness'] = {'availability': 'unavailable', 'error': type(error).__name__}
        services.append(entry)
    return {
        'generated_at': now, 'services': services,
        'limitations': [
            'Process liveness is a /proc command-line observation at generation time.',
            'Data freshness is read from each monitor database read-only; cursor contents are not exported.',
            'Fresh polling does not prove source completeness; see per-source limits.',
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='python -m team_runtime.assistant_awareness')
    commands = parser.add_subparsers(dest='command', required=True)
    inventory = commands.add_parser('inventory', help='read-only operational inventory of configured monitors')
    inventory.add_argument('--config', action='append', required=True, type=Path)
    inventory.add_argument('--output', type=Path)
    inventory.add_argument('--freshness-seconds', type=float, default=DEFAULT_FRESHNESS_SECONDS)
    arguments = parser.parse_args(argv)
    if arguments.command == 'inventory':
        report = operational_inventory(arguments.config, freshness_seconds=arguments.freshness_seconds)
        text = json.dumps(report, indent=2, ensure_ascii=False)
        if arguments.output:
            arguments.output.parent.mkdir(parents=True, exist_ok=True)
            arguments.output.write_text(text + '\n')
        else:
            print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
