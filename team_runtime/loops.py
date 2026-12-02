from __future__ import annotations

import json
import hashlib
import re
import time
import uuid
from typing import Any, Iterable, Mapping


KINDS = ('owed_by_logan', 'waiting_on_other', 'dated_obligation', 'decision_needed')
STATUSES = ('open', 'done', 'dropped', 'snoozed')
PRIORITIES = ('now', 'soon', 'later')
VERDICTS = ('done', 'not_mine', 'ignore_like_this', 'wrong')


def create_schema(db) -> None:
    db.executescript('''
        CREATE TABLE IF NOT EXISTS loops (
            loop_id TEXT PRIMARY KEY, scope TEXT NOT NULL, kind TEXT NOT NULL,
            title TEXT NOT NULL, counterpart TEXT, due_at REAL, status TEXT NOT NULL,
            priority TEXT NOT NULL, evidence_refs TEXT NOT NULL, last_evidence_at REAL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL, revision INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS loops_scope_status ON loops(scope,status,priority,updated_at);
        CREATE TABLE IF NOT EXISTS loop_history (
            history_id INTEGER PRIMARY KEY AUTOINCREMENT, loop_id TEXT, scope TEXT NOT NULL,
            action TEXT NOT NULL, delta TEXT NOT NULL, reason TEXT NOT NULL,
            evidence_refs TEXT NOT NULL, outcome TEXT NOT NULL, created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS loop_history_loop ON loop_history(scope,loop_id,history_id);
        CREATE TABLE IF NOT EXISTS user_rules (
            rule_id INTEGER PRIMARY KEY AUTOINCREMENT, rule_text TEXT NOT NULL, scope TEXT NOT NULL,
            created_at REAL NOT NULL, source_ref TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS user_rules_active ON user_rules(scope,active,rule_id);
        CREATE TABLE IF NOT EXISTS notice_feedback (
            notice_id TEXT PRIMARY KEY, verdict TEXT NOT NULL, created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sweep_notices (
            notice_id TEXT PRIMARY KEY, loop_id TEXT NOT NULL, scope TEXT NOT NULL,
            reason TEXT NOT NULL, created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sweep_usage (
            usage_id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, started_at REAL NOT NULL,
            completed_at REAL NOT NULL, input_tokens INTEGER, cached_input_tokens INTEGER,
            output_tokens INTEGER, prompt_bytes INTEGER NOT NULL, output_bytes INTEGER,
            model TEXT NOT NULL, status TEXT NOT NULL
        );
    ''')


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _refs(value: Any, allowed: set[str]) -> list[str]:
    if not isinstance(value, list) or len(value) > 12 or any(not isinstance(ref, str) or ref not in allowed for ref in value):
        raise ValueError('invalid loop evidence references')
    return sorted(set(value))


def _text(value: Any, name: str, limit: int, *, nullable: bool = False) -> str | None:
    if nullable and value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError('invalid loop ' + name)
    return value.strip()


def validate_delta(delta: Mapping[str, Any], existing: Mapping[str, Any] | None, allowed_refs: set[str]) -> dict[str, Any]:
    fields = {'action', 'loop_id', 'expected_revision', 'kind', 'title', 'counterpart', 'due_at', 'status',
              'priority', 'evidence_refs', 'reason'}
    if not isinstance(delta, Mapping) or set(delta) != fields:
        raise ValueError('invalid loop delta fields')
    action = delta['action']
    if action not in ('open', 'update', 'close', 'no_change'):
        raise ValueError('invalid loop delta action')
    loop_id = delta['loop_id']
    if action == 'open':
        # The ledger assigns new IDs; a model-suggested slug is ignored unless it collides with a real loop.
        if existing is not None:
            raise ValueError('new loop must not reuse an existing loop id')
    elif not isinstance(loop_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,80}', loop_id) or existing is None:
        raise ValueError('unknown loop id')
    elif type(delta['expected_revision']) is not int or delta['expected_revision'] != existing['revision']:
        raise ValueError('stale loop revision')
    refs = _refs(delta['evidence_refs'], allowed_refs)
    if action != 'no_change' and not refs:
        raise ValueError('loop delta requires evidence')
    reason = _text(delta['reason'], 'reason', 500)
    if action == 'no_change':
        if any(delta[name] is not None for name in ('kind', 'title', 'counterpart', 'due_at', 'status', 'priority')):
            raise ValueError('no_change cannot modify a loop')
        return dict(delta) | {'evidence_refs': refs, 'reason': reason}
    kind = delta['kind'] if delta['kind'] is not None else existing['kind'] if existing else None
    title = delta['title'] if delta['title'] is not None else existing['title'] if existing else None
    counterpart = delta['counterpart'] if delta['counterpart'] is not None else existing['counterpart'] if existing else None
    due_at = delta['due_at'] if delta['due_at'] is not None else existing['due_at'] if existing else None
    status = delta['status'] if delta['status'] is not None else existing['status'] if existing else 'open'
    priority = delta['priority'] if delta['priority'] is not None else existing['priority'] if existing else None
    if kind not in KINDS or status not in STATUSES or priority not in PRIORITIES:
        raise ValueError('invalid loop classification')
    title = _text(title, 'title', 240)
    counterpart = _text(counterpart, 'counterpart', 120, nullable=True)
    if due_at is not None and (isinstance(due_at, bool) or not isinstance(due_at, (int, float))):
        raise ValueError('invalid loop due_at')
    if action == 'close' and (status not in ('done', 'dropped') or not refs):
        raise ValueError('close requires done/dropped status and evidence')
    if action != 'close' and status in ('done', 'dropped'):
        raise ValueError('terminal status requires close action')
    return dict(delta) | {'kind': kind, 'title': title, 'counterpart': counterpart, 'due_at': due_at,
                          'status': status, 'priority': priority, 'evidence_refs': refs, 'reason': reason}


def apply_deltas(db, scope: str, deltas: Iterable[Mapping[str, Any]], allowed_refs: Iterable[str],
                 *, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    allowed = set(allowed_refs)
    applied, rejected = [], []
    for raw in deltas:
        loop_id = raw.get('loop_id') if isinstance(raw, Mapping) else None
        row = db.execute('SELECT * FROM loops WHERE scope=? AND loop_id=?', (scope, loop_id)).fetchone() if loop_id else None
        existing = dict(row) if row else None
        try:
            delta = validate_delta(raw, existing, allowed)
        except ValueError as error:
            rejected.append({'loop_id': loop_id, 'error': str(error)})
            db.execute('''INSERT INTO loop_history
                (loop_id,scope,action,delta,reason,evidence_refs,outcome,created_at)
                VALUES (?,?,?,?,?,?,?,?)''',
                (loop_id, scope, raw.get('action', 'invalid') if isinstance(raw, Mapping) else 'invalid',
                 _json(raw), str(error), _json(raw.get('evidence_refs', [])) if isinstance(raw, Mapping) else '[]',
                 'rejected', now))
            continue
        if delta['action'] == 'open':
            loop_id = uuid.uuid4().hex
            db.execute('''INSERT INTO loops
                (loop_id,scope,kind,title,counterpart,due_at,status,priority,evidence_refs,last_evidence_at,created_at,updated_at,revision)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)''',
                (loop_id, scope, delta['kind'], delta['title'], delta['counterpart'], delta['due_at'],
                 delta['status'], delta['priority'], _json(delta['evidence_refs']), now, now, now))
        elif delta['action'] != 'no_change':
            prior_refs = json.loads(existing['evidence_refs'])
            db.execute('''UPDATE loops SET kind=?,title=?,counterpart=?,due_at=?,status=?,priority=?,
                evidence_refs=?,last_evidence_at=?,updated_at=?,revision=revision+1 WHERE scope=? AND loop_id=?''',
                (delta['kind'], delta['title'], delta['counterpart'], delta['due_at'], delta['status'],
                 delta['priority'], _json(sorted(set(prior_refs) | set(delta['evidence_refs']))), now, now, scope, loop_id))
        db.execute('''INSERT INTO loop_history
            (loop_id,scope,action,delta,reason,evidence_refs,outcome,created_at)
            VALUES (?,?,?,?,?,?,?,?)''',
            (loop_id, scope, delta['action'], _json(delta), delta['reason'], _json(delta['evidence_refs']), 'applied', now))
        applied.append(loop_id)
    return {'applied': applied, 'rejected': rejected}


def list_loops(db, scope: str, status: str = 'open', *, limit: int = 100) -> list[dict[str, Any]]:
    if status not in STATUSES and status != 'all':
        raise ValueError('invalid loop status')
    query = 'SELECT * FROM loops WHERE scope=?' + ('' if status == 'all' else ' AND status=?')
    values = (scope,) if status == 'all' else (scope, status)
    rows = db.execute(query + " ORDER BY CASE priority WHEN 'now' THEN 0 WHEN 'soon' THEN 1 ELSE 2 END, due_at IS NULL,due_at,updated_at DESC LIMIT ?", (*values, limit)).fetchall()
    return [dict(row) | {'evidence_refs': json.loads(row['evidence_refs'])} for row in rows]


def compact_open(db, scope: str, *, cap: int = 60) -> dict[str, Any]:
    rows = list_loops(db, scope, 'open', limit=10000)
    shown = [{key: row[key] for key in ('loop_id', 'revision', 'kind', 'title', 'counterpart',
                                        'due_at', 'priority')} for row in rows[:cap]]
    return {'loops': shown, 'omitted': len(rows) - len(shown),
            'omitted_summary': None if len(rows) <= cap else f'{len(rows)-cap} lower-priority older open loops omitted'}


def active_rules(db, scope: str) -> list[dict[str, Any]]:
    return [dict(row) for row in db.execute(
        'SELECT rule_id,rule_text,scope,created_at,source_ref FROM user_rules WHERE active=1 AND scope IN (?,?) ORDER BY rule_id',
        (scope, '*'))]


def feedback(db, scope: str, loop_id: str, verdict: str, note: str = '', *, now: float | None = None) -> dict[str, Any]:
    if verdict not in VERDICTS or not isinstance(note, str) or len(note) > 500:
        raise ValueError('invalid loop feedback')
    row = db.execute('SELECT * FROM loops WHERE scope=? AND loop_id=?', (scope, loop_id)).fetchone()
    if row is None:
        raise ValueError('unknown loop id')
    now = time.time() if now is None else now
    status = 'done' if verdict == 'done' else 'dropped' if verdict in ('not_mine', 'ignore_like_this', 'wrong') else row['status']
    db.execute('UPDATE loops SET status=?,updated_at=?,revision=revision+1 WHERE loop_id=?', (status, now, loop_id))
    source_ref = 'loop_feedback:' + loop_id
    reason = note.strip() or verdict.replace('_', ' ')
    db.execute('''INSERT INTO loop_history(loop_id,scope,action,delta,reason,evidence_refs,outcome,created_at)
                  VALUES (?,?,?,?,?,?,?,?)''',
               (loop_id, scope, 'feedback', _json({'verdict': verdict, 'note': note}), reason, '[]', 'applied', now))
    if verdict in ('not_mine', 'ignore_like_this'):
        rule = (f'Do not assign loops like "{row["title"]}" to Logan.' if verdict == 'not_mine'
                else f'Ignore items like "{row["title"]}" unless new explicit evidence makes them actionable.')
        if note.strip():
            rule += ' ' + note.strip()
        db.execute('INSERT INTO user_rules(rule_text,scope,created_at,source_ref,active) VALUES (?,?,?,?,1)',
                   (rule[:800], scope, now, source_ref))
    return {'loop_id': loop_id, 'status': status, 'verdict': verdict}


def record_notice_feedback(db, notice_id: str, verdict: str, *, now: float | None = None) -> None:
    if not isinstance(notice_id, str) or not notice_id or verdict not in ('keep', 'toss'):
        raise ValueError('invalid notice feedback')
    if db.execute('SELECT 1 FROM sweep_notices WHERE notice_id=?', (notice_id,)).fetchone() is None:
        raise ValueError('unknown notice id')
    db.execute('INSERT INTO notice_feedback(notice_id,verdict,created_at) VALUES (?,?,?) '
               'ON CONFLICT(notice_id) DO UPDATE SET verdict=excluded.verdict,created_at=excluded.created_at',
               (notice_id, verdict, time.time() if now is None else now))


def create_notices(db, scope: str, now: float, reasons: Mapping[str, str] | None = None,
                   *, limit: int = 6) -> list[dict[str, Any]]:
    reasons = reasons or {}
    notices = []
    for row in list_loops(db, scope, 'open', limit=1000):
        due_soon = row['due_at'] is not None and now <= row['due_at'] <= now + 86400
        person_blocked = row['kind'] == 'owed_by_logan' and bool(row['counterpart'])
        if not (due_soon or person_blocked):
            continue
        category = 'due24h' if due_soon else 'person_blocked'
        identity = f"{row['loop_id']}:{row['revision']}:{category}:{row['due_at']}"
        notice_id = 'loop_notice_' + hashlib.sha256(identity.encode()).hexdigest()[:24]
        reason = reasons.get(row['loop_id']) or (
            f"Due within 24 hours: {row['title']}" if due_soon else
            f"{row['counterpart']} is blocked on Logan: {row['title']}")
        inserted = db.execute('INSERT OR IGNORE INTO sweep_notices(notice_id,loop_id,scope,reason,created_at) '
                              'VALUES (?,?,?,?,?)', (notice_id, row['loop_id'], scope, reason[:240], now))
        if inserted.rowcount:
            notices.append({'notice_id': notice_id, 'loop_id': row['loop_id'], 'reason': reason[:240]})
            if len(notices) == limit:
                break
    return notices


def render_brief(rows: Iterable[Mapping[str, Any]], *, max_lines: int = 12) -> list[str]:
    lines = []
    for row in rows:
        due = '' if row.get('due_at') is None else ' due ' + time.strftime('%Y-%m-%d %H:%M', time.localtime(row['due_at']))
        counterpart = '' if not row.get('counterpart') else ' — ' + str(row['counterpart'])
        lines.append(f"[{row['priority']}] {row['title']}{counterpart}{due}")
        if len(lines) == max_lines:
            break
    return lines
