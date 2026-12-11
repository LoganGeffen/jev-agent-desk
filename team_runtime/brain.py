from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping


SECRET = re.compile(
    r'''(?ix)
    \b(?:sk|pk|rk)-[a-z0-9_-]{16,}\b|
    \bauthorization\s*:\s*bearer\s+[^\s,'"]{8,}|
    \bAKIA[A-Z0-9]{12,}\b|
    \b(?:[a-z0-9]+[_-])*(?:api[_-]?key|access[_-]?key[_-]?id|secret[_-]?access[_-]?key|
        access[_-]?token|auth[_-]?token|client[_-]?secret|password|secret)\b\s*[:=]\s*['"]?[^\s,'"]{8,}|
    \b(?:ghp|github_pat|xox[abprs]|eyJ)[A-Za-z0-9._-]{12,}\b|
    -----BEGIN\s+(?:RSA\s+|EC\s+|OPENSSH\s+)?PRIVATE\s+KEY-----
    ''')
WORDS = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{1,63}')
STOP_WORDS = {'a', 'an', 'and', 'are', 'doing', 'for', 'in', 'is', 'it', 'of', 'on', 'the', 'to', 'what'}


def redact(text: str) -> str:
    return SECRET.sub('[REDACTED]', text)


def _timestamp(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) / 1000 if value > 10_000_000_000 else float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except ValueError:
            return None
    return None


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and item.get('type') in ('tool_use', 'tool_result', 'function_call', 'function_call_output'):
                continue
            yield from _strings(item)
    elif isinstance(value, dict):
        for key in ('text', 'input_text', 'output_text', 'content'):
            if key in value:
                yield from _strings(value[key])


def _message(record: Mapping[str, Any]) -> tuple[str | None, str]:
    base = record.get('payload') if isinstance(record.get('payload'), Mapping) else record
    message = base.get('message') if isinstance(base.get('message'), Mapping) else base
    role = message.get('role') or base.get('role') or record.get('role')
    item_type = base.get('type') or record.get('type')
    if role not in ('user', 'assistant'):
        if item_type in ('user_message', 'user'):
            role = 'user'
        elif item_type in ('assistant_message', 'assistant'):
            role = 'assistant'
    if item_type in ('tool_result', 'function_call_output', 'function_call'):
        return None, ''
    content = message.get('content', message.get('message', message)) if isinstance(message, Mapping) else message
    return role if role in ('user', 'assistant') else None, redact(' '.join(_strings(content)))


_INJECTED = re.compile(r'<(system-reminder|environment_context|user_instructions|local-command-caveat)>.*?</\1>', re.S)
_NOT_ASKS = ('<', 'Tool loaded.', '# AGENTS.md', '[Request interrupted', 'This session is being continued', 'Caveat:')


def session_digest(path: Path, *, max_bytes: int = 1024 * 1024) -> dict[str, Any] | None:
    users, assistants = [], []
    first_user = None
    cwd = model = title = None
    title_custom = False
    when = path.stat().st_mtime
    with path.open('rb') as handle:
        head = handle.read(min(512 * 1024, max_bytes))
        size = handle.seek(0, 2)
        handle.seek(max(0, size - max_bytes))
        tail = handle.read(max_bytes)
    lines = head.splitlines()[:400] + tail.splitlines()[1 if size > max_bytes else 0:]
    seen_lines = set()
    for raw in lines:
        line = raw.decode(errors='replace')
        digest_line = hashlib.sha256(raw).digest()
        if digest_line in seen_lines:
            continue
        seen_lines.add(digest_line)
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(row, dict):
            continue
        metadata = row.get('payload') if isinstance(row.get('payload'), dict) else row
        cwd = metadata.get('cwd') if isinstance(metadata.get('cwd'), str) else cwd
        model = metadata.get('model') if isinstance(metadata.get('model'), str) else model
        for key in ('title', 'customTitle', 'aiTitle'):
            if isinstance(row.get(key), str) and row[key].strip() and not (key == 'aiTitle' and title_custom):
                title, title_custom = row[key].strip(), title_custom or key == 'customTitle'
        when = max(when, _timestamp(row.get('timestamp') or row.get('created_at')) or 0)
        role, text = _message(row)
        text = ' '.join(_INJECTED.sub(' ', text).split())[:2000]
        if role == 'user' and (row.get('isMeta') or row.get('isCompactSummary') or text.startswith(_NOT_ASKS)):
            continue
        if role == 'user' and text:
            first_user = first_user or text
            users.append(text)
            users = users[-4:]
        elif role == 'assistant' and text:
            assistants.append(text)
            assistants = assistants[-3:]
    if not users and not assistants:
        return None
    first = first_user or title or path.stem
    last_ask = users[-1] if users else ''
    last_result = assistants[-1] if assistants else ''
    name = title or first[:120]
    body = '\n'.join(part for part in (
        'Title: ' + name,
        'Cwd: ' + (cwd or ''),
        'Model: ' + (model or ''),
        'First ask: ' + first,
        'Recent asks: ' + ' | '.join(users[-3:]),
        'Last result: ' + last_result,
    ) if part.split(': ', 1)[-1])
    return {'title': name, 'body': body[:8000], 'when': when, 'cwd': cwd, 'model': model,
            'last_ask': last_ask[:400], 'last_result': last_result[:400]}


class Brain:
    def __init__(self, path: str | Path, aliases: str | Path | Mapping[str, Any] | None = None, *, read_only: bool = False):
        self.path = Path(path)
        uri = f'file:{self.path.resolve()}?mode=ro' if read_only else str(self.path)
        self.db = sqlite3.connect(uri, uri=read_only, timeout=5)
        self.db.row_factory = sqlite3.Row
        if not read_only:
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('PRAGMA synchronous=FULL')
            self._create_schema()
        self.aliases = self._load_aliases(aliases)

    def _create_schema(self) -> None:
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS brain_documents (
                ref TEXT PRIMARY KEY, scope TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
                body TEXT NOT NULL, when_at REAL, metadata TEXT NOT NULL, fingerprint TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS brain_documents_kind ON brain_documents(kind,scope,when_at);
            CREATE TABLE IF NOT EXISTS brain_index_state (
                source_key TEXT PRIMARY KEY, cursor TEXT NOT NULL, updated_at REAL NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS brain_fts USING fts5(
                ref UNINDEXED, scope UNINDEXED, kind UNINDEXED, title, body,
                tokenize='unicode61 remove_diacritics 2'
            );
        ''')
        self.db.commit()

    @staticmethod
    def _load_aliases(source: str | Path | Mapping[str, Any] | None) -> dict[str, list[str]]:
        if source is None:
            return {}
        if isinstance(source, Mapping):
            raw = source
        else:
            try:
                raw = json.loads(Path(source).read_text())
            except (OSError, json.JSONDecodeError):
                return {}
        aliases = {}
        for canonical, values in raw.items() if isinstance(raw, Mapping) else ():
            if isinstance(canonical, str) and isinstance(values, list):
                aliases[canonical.lower()] = [value for value in values if isinstance(value, str) and value]
        return aliases

    def close(self) -> None:
        self.db.close()

    def upsert(self, *, ref: str, scope: str, kind: str, title: str, body: str,
               when: float | None = None, metadata: Mapping[str, Any] | None = None) -> bool:
        title, body = redact(title)[:500], redact(body)[:20000]
        fingerprint = hashlib.sha256((scope + '\0' + kind + '\0' + title + '\0' + body + '\0' + str(when)).encode()).hexdigest()
        old = self.db.execute('SELECT fingerprint FROM brain_documents WHERE ref=?', (ref,)).fetchone()
        if old and old['fingerprint'] == fingerprint:
            return False
        if old:
            self.db.execute('DELETE FROM brain_fts WHERE ref=?', (ref,))
        self.db.execute('''INSERT INTO brain_documents(ref,scope,kind,title,body,when_at,metadata,fingerprint,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(ref) DO UPDATE SET scope=excluded.scope,kind=excluded.kind,
            title=excluded.title,body=excluded.body,when_at=excluded.when_at,metadata=excluded.metadata,
            fingerprint=excluded.fingerprint,updated_at=excluded.updated_at''',
            (ref, scope, kind, title, body, when, json.dumps(metadata or {}, sort_keys=True), fingerprint, time.time()))
        self.db.execute('INSERT INTO brain_fts(ref,scope,kind,title,body) VALUES (?,?,?,?,?)',
                        (ref, scope, kind, title, body))
        return True

    def index_monitor_db(self, path: str | Path, scope: str) -> int:
        source = sqlite3.connect(f'file:{Path(path).resolve()}?mode=ro', uri=True)
        source.row_factory = sqlite3.Row
        changed = 0
        source_key = 'events:' + scope + ':' + str(Path(path).resolve())
        state = self.db.execute('SELECT cursor FROM brain_index_state WHERE source_key=?', (source_key,)).fetchone()
        last_rowid = int(state['cursor']) if state else 0
        maximum = last_rowid
        try:
            rows = source.execute('SELECT rowid,event_id,source_id,evidence_ref,payload,accepted_at FROM source_events WHERE rowid>? ORDER BY rowid', (last_rowid,))
            for row in rows:
                maximum = row['rowid']
                try:
                    payload = json.loads(row['payload'])
                except (json.JSONDecodeError, TypeError):
                    continue
                title, parts = _event_text(payload)
                if not title and not parts:
                    continue
                changed += self.upsert(ref=f"event:{scope}:{row['event_id']}", scope=scope, kind='source_event',
                    title=title or row['source_id'], body='\n'.join(parts), when=row['accepted_at'],
                    metadata={'event_id': row['event_id'], 'evidence_ref': row['evidence_ref'], 'source_id': row['source_id']})
        finally:
            source.close()
        self.db.execute('INSERT INTO brain_index_state(source_key,cursor,updated_at) VALUES (?,?,?) '
                        'ON CONFLICT(source_key) DO UPDATE SET cursor=excluded.cursor,updated_at=excluded.updated_at',
                        (source_key, str(maximum), time.time()))
        self.db.commit()
        return changed

    def index_sessions(self, roots: Iterable[str | Path], *, active_within_days: float = 30,
                       max_sessions: int = 100) -> int:
        cutoff = time.time() - active_within_days * 86400
        changed = 0
        paths = []
        for root in roots:
            for path in Path(root).expanduser().glob('**/*.jsonl'):
                try:
                    if path.stat().st_mtime < cutoff:
                        continue
                except OSError:
                    continue
                paths.append(path)
        for path in sorted(paths, key=lambda item: item.stat().st_mtime, reverse=True)[:max_sessions]:
            try:
                stat = path.stat()
                source_key = 'session:' + hashlib.sha256(str(path.resolve()).encode()).hexdigest()
                cursor = f'digest-v2:{stat.st_mtime_ns}:{stat.st_size}'
                old = self.db.execute('SELECT cursor FROM brain_index_state WHERE source_key=?', (source_key,)).fetchone()
                if old and old['cursor'] == cursor:
                    continue
                digest = session_digest(path)
            except OSError:
                continue
            if not digest:
                continue
            ref = 'session:' + hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:24]
            changed += self.upsert(ref=ref, scope='shared', kind='session', title=digest['title'],
                body=digest['body'], when=digest['when'], metadata={key: digest.get(key) for key in
                ('cwd', 'model', 'last_ask', 'last_result')} | {'path_hash': ref.split(':', 1)[1]})
            self.db.execute('INSERT INTO brain_index_state(source_key,cursor,updated_at) VALUES (?,?,?) '
                            'ON CONFLICT(source_key) DO UPDATE SET cursor=excluded.cursor,updated_at=excluded.updated_at',
                            (source_key, cursor, time.time()))
        self.db.commit()
        return changed

    def index_memory(self, root: str | Path) -> int:
        changed = 0
        for path in Path(root).expanduser().glob('*.md'):
            try:
                body = path.read_text(errors='replace')
                when = path.stat().st_mtime
            except OSError:
                continue
            title = next((line.lstrip('# ').strip() for line in body.splitlines() if line.startswith('#')), path.stem)
            source_key = 'memory:' + str(path.resolve())
            cursor = hashlib.sha256(body.encode()).hexdigest()
            old = self.db.execute('SELECT cursor FROM brain_index_state WHERE source_key=?', (source_key,)).fetchone()
            if old and old['cursor'] == cursor:
                continue
            changed += self.upsert(ref='memory:' + path.name, scope='shared', kind='memory', title=title,
                                   body=body, when=when, metadata={'name': path.name})
            self.db.execute('INSERT INTO brain_index_state(source_key,cursor,updated_at) VALUES (?,?,?) '
                            'ON CONFLICT(source_key) DO UPDATE SET cursor=excluded.cursor,updated_at=excluded.updated_at',
                            (source_key, cursor, time.time()))
        self.db.commit()
        return changed

    def index_voice(self, db_path: str | Path) -> int:
        """One document per voice-agent tool call that carries Logan's words: what he said and what the agent did with it."""
        path = Path(db_path).expanduser().resolve()
        if not path.exists():
            return 0
        source = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
        source.row_factory = sqlite3.Row
        source_key = 'voice:' + str(path)
        state = self.db.execute('SELECT cursor FROM brain_index_state WHERE source_key=?', (source_key,)).fetchone()
        last = int(state['cursor']) if state else 0
        changed = 0
        try:
            for row in source.execute("SELECT id,at,session,text,detail FROM events WHERE kind='voice' AND id>? ORDER BY id", (last,)):
                last = row['id']
                try:
                    detail = json.loads(row['detail'] or '{}')
                except json.JSONDecodeError:
                    continue
                said = (row['text'] or '').strip()
                tool = str(detail.get('tool') or 'a tool')
                args = '; '.join(f'{key}: {value}' for key, value in (detail.get('args') or {}).items()
                                 if key != 'logan_said' and value not in (None, '', [], {}))
                if not said:
                    continue
                lines = [f'Logan said to the voice agent: {said}']
                lines.append(f'The voice agent called {tool}' + (f' with {args}' if args else '') + '.')
                if detail.get('error'):
                    lines.append(f"It failed: {detail['error']}")
                changed += self.upsert(ref=f"voice:{row['id']}", scope='shared', kind='voice',
                    title=said, body='\n'.join(lines), when=row['at'],
                    metadata={'row': row['id'], 'conversation': row['session'], 'tool': tool})
        finally:
            source.close()
        self.db.execute('INSERT INTO brain_index_state(source_key,cursor,updated_at) VALUES (?,?,?) '
                        'ON CONFLICT(source_key) DO UPDATE SET cursor=excluded.cursor,updated_at=excluded.updated_at',
                        (source_key, str(last), time.time()))
        self.db.commit()
        return changed

    def index_loops(self, db_path: str | Path, scope: str) -> int:
        source = sqlite3.connect(f'file:{Path(db_path).resolve()}?mode=ro', uri=True)
        source.row_factory = sqlite3.Row
        changed = 0
        try:
            for row in source.execute('SELECT * FROM loops WHERE scope=?', (scope,)):
                body = f"{row['kind']} {row['priority']} {row['status']} {row['counterpart'] or ''} {row['title']}"
                changed += self.upsert(ref='loop:' + row['loop_id'], scope=scope, kind='loop', title=row['title'],
                    body=body, when=row['updated_at'], metadata={'loop_id': row['loop_id'], 'status': row['status']})
        finally:
            source.close()
        self.db.commit()
        return changed

    def _query(self, query: str) -> str:
        terms = [term.lower().replace('"', '') for term in WORDS.findall(query)[:20]
                 if term.lower() not in STOP_WORDS]
        groups = []
        for term in dict.fromkeys(terms):
            expanded = {term}
            for canonical, aliases in self.aliases.items():
                aliases = {alias.lower() for alias in aliases}
                if term == canonical or term in aliases:
                    expanded |= aliases | {canonical}
            quoted = ['"' + value + '"' for value in sorted(expanded)]
            groups.append(quoted[0] if len(quoted) == 1 else '(' + ' OR '.join(quoted) + ')')
        return ' AND '.join(groups)

    def search(self, query: str, scope: str | None = None, kinds: Iterable[str] | None = None,
               limit: int = 8) -> list[dict[str, Any]]:
        if not isinstance(query, str) or not query.strip() or not 1 <= limit <= 20:
            raise ValueError('invalid brain search')
        expression = self._query(query)
        if not expression:
            return []
        clauses, values = ['brain_fts MATCH ?'], [expression]
        if scope:
            clauses.append('(d.scope=? OR d.scope=\'shared\')')
            values.append(scope)
        kinds = tuple(kinds or ())
        if kinds:
            clauses.append('d.kind IN (' + ','.join('?' for _ in kinds) + ')')
            values.extend(kinds)
        rows = self.db.execute(f'''SELECT d.*,bm25(brain_fts,8.0,1.0) AS rank
            FROM brain_fts JOIN brain_documents d ON d.ref=brain_fts.ref
            WHERE {' AND '.join(clauses)} ORDER BY rank LIMIT ?''', (*values, min(100, limit * 5))).fetchall()
        now = time.time()
        ranked = sorted(rows, key=lambda row: float(row['rank']) - (1.5 / (1 + max(0, now - (row['when_at'] or 0)) / 86400)))[:limit]
        return [{'kind': row['kind'], 'ref': row['ref'], 'title': row['title'], 'when': row['when_at'],
                 'snippet': _snippet(row['body'], query)} for row in ranked]

    def sessions(self, active_within_hours: float = 24) -> list[dict[str, Any]]:
        if isinstance(active_within_hours, bool) or not isinstance(active_within_hours, (int, float)) or not 0 < active_within_hours <= 720:
            raise ValueError('invalid session window')
        cutoff = time.time() - active_within_hours * 3600
        rows = self.db.execute("SELECT * FROM brain_documents WHERE kind='session' AND when_at>=? ORDER BY when_at DESC LIMIT 100", (cutoff,)).fetchall()
        result = []
        for row in rows:
            meta = json.loads(row['metadata'])
            age = time.time() - row['when_at']
            result.append({'ref': row['ref'], 'name': row['title'], 'cwd': meta.get('cwd'),
                           'last_ask': meta.get('last_ask', ''), 'last_result': meta.get('last_result', ''),
                           'when': row['when_at'], 'state': 'working' if age < 900 and not meta.get('last_result') else 'idle'})
        return result


def _event_text(payload: Any) -> tuple[str, list[str]]:
    if not isinstance(payload, dict):
        return '', []
    title, parts = '', []
    def add(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            parts.append(value.strip()[:2000])
    for message in payload.get('messages', []):
        if isinstance(message, dict):
            title = title or str(message.get('subject') or '')
            for key in ('subject', 'from', 'sender', 'snippet', 'text'):
                add(message.get(key))
    for item in payload.get('threads', []):
        if isinstance(item, dict):
            add(item.get('text') or item.get('content'))
    for item in payload.get('files', []) + payload.get('documents', []):
        if isinstance(item, dict):
            title = title or str(item.get('name') or item.get('title') or '')
            add(item.get('name') or item.get('title'))
            add(item.get('editor') or item.get('lastModifyingUser'))
    for key in ('title', 'summary', 'subject', 'text', 'snippet', 'start', 'end', 'from'):
        value = payload.get(key)
        if key in ('title', 'summary', 'subject') and isinstance(value, str):
            title = title or value
        add(value)
    return redact(title)[:500], [redact(part) for part in parts[:20]]


def _snippet(body: str, query: str) -> str:
    compact = ' '.join(body.split())
    terms = [term.lower() for term in WORDS.findall(query)]
    positions = [compact.lower().find(term) for term in terms if compact.lower().find(term) >= 0]
    start = max(0, min(positions) - 80) if positions else 0
    text = compact[start:start + 400]
    return ('…' if start else '') + text + ('…' if start + 400 < len(compact) else '')
