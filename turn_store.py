#!/usr/bin/env python3
"""One SQLite file of what happened in Claude Code and Codex sessions, written by hooks and read by the voice connector.

Run as a hook (`turn_store.py hook --provider claude|codex`) it records one row per moment: session start and end,
prompt submitted, turn end with the full final reply, turn failure and input needed. It never prints and always exits 0.
Mid-turn progress is not recorded; `turn_steps` reads it from the live transcript on demand.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

DB = Path('~/.local/state/jev-voice/context.sqlite3').expanduser()
SCHEMA = '''
create table if not exists events(
    id integer primary key, at real not null, kind text not null, provider text, session text, turn integer,
    cwd text, transcript text, offset integer, text text, detail text);
create index if not exists events_session on events(session, id);
create index if not exists events_turn on events(turn);
create table if not exists touches(event integer not null, ref text not null, primary key(event, ref)) without rowid;
create index if not exists touches_ref on touches(ref);
create table if not exists bookmarks(conversation text primary key, row integer not null, at real not null);
create table if not exists names(session text primary key, name text not null, provider text, seen real not null);
'''
ENDS = ('reply', 'failed', 'interrupted')
SESSION = re.compile(r'[0-9a-fA-F-]{36}')
REF_KEY = re.compile(r'(^|_)(id|ids|path|paths|url|uri|file|files|channel|thread|ts|key|doc|document)$', re.I)
PATH_IN_TEXT = re.compile(r'(?<![\w/.~-])(~?/(?:[\w.@%+=-]+/)*[\w.@%+=-]+)')
URL_IN_TEXT = re.compile(r'https?://[^\s"\'<>)\]]+')
MAX_REFS, MAX_SLICE = 200, 48_000_000


def connect(path=DB):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=3)
    con.execute('pragma journal_mode=wal')
    con.executescript(SCHEMA)
    return closing(con)


def add(con, kind, *, provider=None, session=None, turn=None, cwd=None, transcript=None, offset=None, text=None,
        detail=None, at=None):
    cursor = con.execute('insert into events(at, kind, provider, session, turn, cwd, transcript, offset, text, detail) '
                         'values (?,?,?,?,?,?,?,?,?,?)',
                         (at or time.time(), kind, provider, session, turn, cwd, transcript, offset, text,
                          json.dumps(detail, ensure_ascii=False) if detail is not None else None))
    return cursor.lastrowid


def latest_turn(con, session):
    """The session's latest prompt row and whether an end has been recorded for it."""
    row = con.execute("select id, transcript, offset, detail, provider from events where session = ? and kind = 'prompt' "
                      'order by id desc limit 1', (session,)).fetchone()
    if not row:
        return None, True
    placeholders = ','.join('?' * len(ENDS))
    ended = con.execute(f'select 1 from events where turn = ? and kind in ({placeholders}) limit 1', (row[0], *ENDS)).fetchone()
    return row, bool(ended)


# ---- transcript slices -----------------------------------------------------------
def size_of(path):
    try:
        return os.path.getsize(path)
    except (OSError, TypeError):
        return 0


def slice_lines(path, start=0, end=None):
    """JSON rows between two byte offsets. A slice larger than MAX_SLICE keeps only its newest part."""
    try:
        stream = open(path, 'rb')
    except (OSError, TypeError):
        return
    with stream:
        stop = end if end is not None else size_of(path)
        start = max(int(start or 0), 0)
        if stop - start > MAX_SLICE:
            start = stop - MAX_SLICE
            stream.seek(start)
            stream.readline()
        else:
            stream.seek(start)
        while stream.tell() < stop:
            line = stream.readline()
            if not line:
                break
            # Claude writes bulky request snapshots beside the conversation rows; only conversation rows matter here.
            if line.startswith(b'{"type":"') and not line.startswith((b'{"type":"user"', b'{"type":"assistant"', b'{"type":"system"',
                                                                      b'{"type":"event_msg"', b'{"type":"session_meta"')):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def text_of(content):
    if isinstance(content, str):
        return content
    parts = []
    for item in content or ():
        if isinstance(item, dict) and isinstance(item.get('text'), str) and item.get('type') in ('text', 'Text', 'input_text',
                                                                                                 'output_text'):
            parts.append(item['text'])
        elif isinstance(item, str):
            parts.append(item)
    return '\n'.join(parts)


def stamp(value):
    if isinstance(value, (int, float)):
        return value / 1000 if value > 1e11 else float(value)
    if not value:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def local_path(value):
    value = str(value or '')
    return value[7:] if value.startswith('file://') else value


def claude_steps(rows):
    steps, calls = [], {}
    for row in rows:
        kind = row.get('type')
        if kind not in ('user', 'assistant') or row.get('isSidechain') or row.get('isMeta') or row.get('isCompactSummary'):
            continue
        at = stamp(row.get('timestamp'))
        content = (row.get('message') or {}).get('content')
        if kind == 'user':
            for item in content if isinstance(content, list) else ():
                if isinstance(item, dict) and item.get('type') == 'tool_result' and item.get('tool_use_id') in calls:
                    step = calls[item['tool_use_id']]
                    step['output'] = text_of(item.get('content'))
                    step['failed'] = bool(item.get('is_error'))
                    step['done'] = at
            text = text_of(content)
            if text.strip():
                steps.append({'kind': 'ask', 'at': at, 'text': text})
            continue
        for item in content if isinstance(content, list) else ():
            if not isinstance(item, dict):
                continue
            if item.get('type') == 'text' and (item.get('text') or '').strip():
                steps.append({'kind': 'text', 'at': at, 'text': item['text']})
            elif item.get('type') == 'thinking' and (item.get('thinking') or '').strip():
                steps.append({'kind': 'thought', 'at': at, 'text': item['thinking']})
            elif item.get('type') == 'tool_use':
                step = {'kind': 'tool', 'at': at, 'name': item.get('name') or 'tool',
                        'input': item.get('input') if isinstance(item.get('input'), dict) else {}}
                calls[item.get('id')] = step
                steps.append(step)
    return steps


def codex_steps(rows, turn_id=None):
    steps = []
    for row in rows:
        payload = row.get('payload') if isinstance(row.get('payload'), dict) else {}
        if row.get('type') != 'event_msg' or (turn_id and payload.get('turn_id') not in (None, turn_id)):
            continue
        kind, at = payload.get('type'), stamp(row.get('timestamp'))
        if kind == 'turn_aborted':
            steps.append({'kind': 'aborted', 'at': at, 'text': str(payload.get('reason') or 'interrupted')})
            continue
        item = payload.get('item') if kind == 'item_completed' and isinstance(payload.get('item'), dict) else None
        if not item:
            continue
        at = stamp(payload.get('completed_at_ms')) or at
        what = item.get('type')
        if what == 'UserMessage':
            text = text_of(item.get('content'))
            if text.strip():
                steps.append({'kind': 'ask', 'at': at, 'text': text})
        elif what == 'AgentMessage':
            text = text_of(item.get('content'))
            if text.strip():
                steps.append({'kind': 'text', 'at': at, 'text': text})
        elif what == 'CommandExecution':
            command = item.get('command')
            command = command[-1] if isinstance(command, list) and command else str(command or '')
            paths = [local_path(p.get('path')) for p in item.get('parsed_cmd') or () if isinstance(p, dict) and p.get('path')]
            steps.append({'kind': 'tool', 'at': at, 'name': 'shell', 'input': {'command': command, 'paths': paths},
                          'cwd': local_path(item.get('cwd')), 'output': item.get('aggregated_output') or '',
                          'failed': item.get('exit_code') not in (0, None), 'done': at})
        elif what == 'McpToolCall':
            arguments = item.get('arguments') if isinstance(item.get('arguments'), dict) else {}
            result = item.get('result')
            output = text_of(result.get('content')) if isinstance(result, dict) else ''
            steps.append({'kind': 'tool', 'at': at, 'name': f"{item.get('server')}.{item.get('tool')}", 'input': arguments,
                          'output': output or json.dumps(result, ensure_ascii=False)[:20000], 'done': at,
                          'failed': item.get('status') not in ('completed', None)})
        elif what == 'FileChange':
            changes = item.get('changes') if isinstance(item.get('changes'), dict) else {}
            diff = '\n'.join(str((change or {}).get('unified_diff') or '') for change in changes.values() if isinstance(change, dict))
            steps.append({'kind': 'tool', 'at': at, 'name': 'edit', 'input': {'paths': [local_path(p) for p in changes]},
                          'output': diff, 'done': at})
        elif what == 'ImageView':
            steps.append({'kind': 'tool', 'at': at, 'name': 'view image', 'input': {'path': local_path(item.get('path'))},
                          'done': at})
        elif what == 'Extension':
            steps.append({'kind': 'tool', 'at': at, 'name': str(item.get('kind') or 'extension'),
                          'input': {k: v for k, v in item.items() if k in ('query', 'url') and v}, 'done': at})
    return steps


def turn_steps(provider, path, start=0, end=None, turn_id=None):
    rows = slice_lines(path, start, end)
    return codex_steps(rows, turn_id) if provider == 'codex' else claude_steps(rows)


def codex_turn_id(path, start):
    for row in slice_lines(path, start):
        payload = row.get('payload') if isinstance(row.get('payload'), dict) else {}
        if row.get('type') == 'event_msg' and payload.get('type') == 'task_started' and payload.get('turn_id'):
            return payload['turn_id']
    return None


# ---- touches ----------------------------------------------------------------------
def absolute(value, cwd=None):
    value = local_path(value).strip()
    if value.startswith('~'):
        return os.path.expanduser(value)
    if value.startswith('/') or not cwd or '://' in value:
        return value
    return os.path.normpath(os.path.join(cwd, value))


def refs_in(value, key='', cwd=None, out=None):
    """String values held under id-, path- or link-like keys, wherever they sit in a tool's input."""
    out = [] if out is None else out
    if isinstance(value, dict):
        for name, inner in value.items():
            refs_in(inner, str(name), cwd, out)
    elif isinstance(value, list):
        for inner in value[:50]:
            refs_in(inner, key, cwd, out)
    elif isinstance(value, str) and REF_KEY.search(key) and 0 < len(value) <= 400 and '\n' not in value:
        out.append(absolute(value, cwd) if re.search(r'(^|_)(path|paths|file|files)$', key, re.I) else value)
    return out


def refs_in_text(text):
    text = text or ''
    found = [os.path.expanduser(p) for p in PATH_IN_TEXT.findall(text) if p.count('/') >= 2]
    return found + [u.rstrip('.,;') for u in URL_IN_TEXT.findall(text)]


def touched_by(steps, cwd=None):
    refs = []
    for step in steps:
        if step['kind'] == 'ask':
            refs += refs_in_text(step['text'])
        elif step['kind'] == 'tool':
            where = step.get('cwd') or cwd
            refs += refs_in(step.get('input'), cwd=where)
            command = (step.get('input') or {}).get('command')
            if isinstance(command, str):
                refs += refs_in_text(command)
    seen = []
    for ref in refs:
        if ref and ref not in seen and ref not in ('/', '/dev/null'):
            seen.append(ref)
    return seen[:MAX_REFS]


def record_touches(con, turn, steps, cwd=None):
    con.executemany('insert or ignore into touches(event, ref) values (?, ?)', [(turn, ref) for ref in touched_by(steps, cwd)])


# ---- hook -------------------------------------------------------------------------
def record(payload, provider, db=DB, now=None):
    if not isinstance(payload, dict) or payload.get('agent_id'):
        return None
    event, session = payload.get('hook_event_name'), str(payload.get('session_id') or '')
    if not SESSION.fullmatch(session):
        return None
    transcript = payload.get('transcript_path') or None
    common = {'provider': provider, 'session': session, 'cwd': payload.get('cwd'), 'transcript': transcript,
              'offset': size_of(transcript), 'at': now}
    with connect(db) as con:
        with con:
            if event == 'SessionStart':
                return add(con, 'session_start', detail={'source': payload.get('source')}, **common)
            if event == 'SessionEnd':
                return add(con, 'session_end', detail={'reason': payload.get('reason')}, **common)
            if event == 'UserPromptSubmit':
                detail = {'turn_id': payload['turn_id']} if payload.get('turn_id') else None
                row = add(con, 'prompt', text=str(payload.get('prompt') or ''), detail=detail, **common)
                con.execute('update events set turn = ? where id = ?', (row, row))
                return row
            # A message sent while the session is still working gets no end of its own: the next stop answers it too,
            # and is recorded under the latest prompt. A turn can also stop more than once; later ends join the same turn.
            turn = latest_turn(con, session)[0]
            turn_row = turn[0] if turn else None
            if event == 'Stop':
                row = add(con, 'reply', turn=turn_row, text=str(payload.get('last_assistant_message') or ''), **common)
            elif event == 'StopFailure':
                error = payload.get('error') or payload.get('error_message') or payload.get('reason') or ''
                row = add(con, 'failed', turn=turn_row, text=error if isinstance(error, str) else json.dumps(error), **common)
            elif event in ('PermissionRequest', 'PreToolUse'):
                tool = payload.get('tool_name')
                return add(con, 'needs_input', turn=turn_row, text=str(tool or ''),
                           detail={'tool': tool, 'input': payload.get('tool_input')}, **common)
            elif event == 'Notification':
                kind = payload.get('notification_type') or ''
                if kind in ('idle_prompt', 'auth_success', 'permission_prompt'):
                    return None
                return add(con, 'needs_input', turn=turn_row, text=str(payload.get('message') or ''), detail={'type': kind}, **common)
            else:
                return None
        # The row above is committed; touches are a second, slower pass over the turn's transcript slice.
        if turn and event in ('Stop', 'StopFailure') and transcript:
            try:
                detail = json.loads(turn[3]) if turn[3] else {}
                steps = turn_steps(provider, transcript, turn[2], None, detail.get('turn_id'))
                with con:
                    record_touches(con, turn_row, steps, payload.get('cwd'))
            except (OSError, ValueError, sqlite3.Error):
                pass
        return row


def main():
    try:
        provider = sys.argv[sys.argv.index('--provider') + 1] if '--provider' in sys.argv else 'claude'
        db = Path(sys.argv[sys.argv.index('--db') + 1]).expanduser() if '--db' in sys.argv else DB
        record(json.loads(sys.stdin.read()), provider, db)
    except Exception:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
