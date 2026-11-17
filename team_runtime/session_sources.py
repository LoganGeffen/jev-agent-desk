from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from .connected_sources import NativeUserSource
from .models import SourceEvent
from .sources import SourceBatch, SourceCoverageError, read_metadata


def records(path, offset=0, budget=16 * 1024 * 1024, *, report_null_gaps=False):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise SourceCoverageError('session file identity rejected')
        if offset > info.st_size:
            raise SourceCoverageError('session log was truncated')
        stream.seek(offset)
        start = offset
        while stream.tell() - start < budget:
            position = stream.tell()
            line = stream.readline(16 * 1024 * 1024 + 1)
            if len(line) > 16 * 1024 * 1024:
                raise SourceCoverageError('session record exceeds 16 MiB bound')
            if not line or not line.endswith(b'\n'):
                break
            if report_null_gaps and b'\0' in line and not line.strip(b'\0\r\n'):
                yield position, stream.tell(), {'type': 'session_null_gap', 'sha256': hashlib.sha256(line).hexdigest()}
                continue
            try:
                item = json.loads(line)
            except ValueError as error:
                raise SourceCoverageError('invalid session record') from error
            yield position, stream.tell(), item


def codex_threads(config):
    database = Path(config.get('codex_database', Path.home() / '.codex/state_5.sqlite')).resolve()
    with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=1) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            'SELECT id,rollout_path,cwd,updated_at FROM threads WHERE updated_at >= ? AND agent_path IS NULL ORDER BY updated_at DESC LIMIT ?',
            (config.get('since', time.time() - 14 * 86400), config.get('max_sessions', 100)))]


def validate_codex(path, thread, project=None):
    first = next(records(path), None)
    if not first or first[2].get('type') != 'session_meta':
        raise SourceCoverageError('native session metadata missing')
    meta = first[2]['payload']
    if meta.get('id') != thread or (project and Path(meta['cwd']).resolve() != Path(project).resolve()):
        raise SourceCoverageError('native session identity changed')
    return meta


class LocalNativeUserSource(NativeUserSource):
    def __init__(self, source_id, scope, config):
        super().__init__(source_id, scope, config, None)

    def close(self):
        pass

    def poll(self, cursor):
        binding = read_metadata(Path(self.config['binding_path'])) if self.config.get('binding_path') else {
            'generation': 0, 'project': self.config['project'], 'active_thread': self.config['thread_id'],
            'entries': [self.config]}
        entries = binding['entries']
        if (Path(binding['project']).resolve() != Path(self.config['project']).resolve() or
                not 1 <= len(entries) <= 100 or len({e['thread_id'] for e in entries}) != len(entries) or
                binding['active_thread'] not in {e['thread_id'] for e in entries}):
            raise SourceCoverageError('invalid native binding')
        old = json.loads(cursor) if cursor else {}
        if old.get('generation', 0) > binding['generation']:
            raise SourceCoverageError('native binding generation regressed')
        cursors = old.get('threads', {}) if 'threads' in old or not old else {self.config['thread_id']: cursor}
        updated, events = dict(cursors), []
        root = Path(self.config.get('codex_sessions', Path.home() / '.codex/sessions')).resolve()
        for entry in entries:
            thread = entry['thread_id']
            if not re.fullmatch(r'[0-9a-f-]{36}', thread):
                raise SourceCoverageError('invalid thread id')
            previous = json.loads(cursors[thread]) if thread in cursors else {}
            if previous.get('thread_id', thread) != thread:
                raise SourceCoverageError('native cursor belongs to another thread')
            floor = previous.get('anchor') or entry.get('after_turn_id') or self.config.get('after_turn_id')
            if not floor and thread != self.config['thread_id']:
                raise SourceCoverageError('successor capture floor missing')
            files = sorted(root.glob(f'*/*/*/*{thread}*.jsonl'))
            if not files or len(files) > 100:
                raise SourceCoverageError('native history unavailable or exceeds bound')
            found = not floor or bool(previous.get('files'))
            positions = dict(previous.get('files', {}))
            last_turn = floor
            excluded = set(entry.get('excluded_user_item_ids', self.config.get('excluded_user_item_ids', [])))
            total = 0
            for path in files:
                validate_codex(path, thread, self.config['project'])
                offset = positions.get(str(path), 0)
                if path.stat().st_size - offset > 32 * 1024 * 1024:
                    raise SourceCoverageError('native backlog exceeds per-file bound')
                for _, end, row in records(path, offset, budget=32 * 1024 * 1024):
                    total += 1
                    if total > 100000:
                        raise SourceCoverageError('native history exceeds record bound')
                    positions[str(path)] = end
                    payload = row.get('payload', {})
                    if row.get('type') == 'event_msg' and payload.get('turn_id') == floor:
                        found = True
                    if row.get('type') != 'event_msg' or payload.get('type') != 'item_completed':
                        continue
                    item = payload.get('item', {})
                    if item.get('type') not in ('UserMessage', 'userMessage'):
                        continue
                    if payload.get('thread_id') != thread:
                        raise SourceCoverageError('cross-thread native event')
                    if not found:
                        continue
                    last_turn = payload['turn_id']
                    if registry := self.config.get('automated_input_registry'):
                        from .proactive_inputs import is_registered_input
                        if is_registered_input(registry, thread, item):
                            continue
                    if item['id'] in excluded:
                        expected = entry.get('excluded_user_item_digests', self.config.get('excluded_user_item_digests', {})).get(item['id'])
                        if not expected or hashlib.sha256(json.dumps(item['content'], sort_keys=True).encode()).hexdigest() != expected:
                            raise SourceCoverageError('excluded bootstrap content changed')
                        continue
                    for index, part in enumerate(item['content']):
                        if part.get('type') != 'text':
                            continue
                        text = part['text']
                        if not isinstance(text, str) or len(text.encode()) > 64 * 1024:
                            raise SourceCoverageError('native user text exceeds bound')
                        identity = f"{thread}/{payload['turn_id']}/{item['id']}/{index}"
                        events.append(SourceEvent(hashlib.sha256(identity.encode()).hexdigest(), identity, 1,
                            {'kind': 'native_user_text', 'text': text, 'timestamp': row.get('timestamp'),
                             'role': 'user', 'thread_id': thread, 'thread_ref': 'native-thread:' + thread},
                            'native-user:' + identity))
            if not found:
                raise SourceCoverageError('native capture anchor missing in retained shards')
            updated[thread] = json.dumps({'thread_id': thread, 'anchor': last_turn, 'files': positions}, sort_keys=True)
        result = json.dumps({'generation': binding['generation'], 'threads': updated}, sort_keys=True)
        return None if result == cursor else SourceBatch(result, tuple(events))


def safe_text(value):
    value = re.sub(r'(?i)\bBearer\s+\S+|\bsk-[A-Za-z0-9_-]{16,}|\bAKIA[A-Z0-9]{16}\b', '[credential redacted]', value)
    value = re.sub(r'(?i)([?&](?:token|key|secret|signature|auth)=)[^&\s]+', r'\1[redacted]', value)
    value = re.sub(r'(?im)(api[_ -]?key|access[_ -]?token|secret|password)\s*[:=]\s*\S+', r'\1=[redacted]', value)
    return value


def session_message(row, provider):
    if provider == 'codex':
        p = row.get('payload', {})
        if row.get('type') != 'response_item' or p.get('type') != 'message' or p.get('role') not in ('user', 'assistant'):
            return None
        if p.get('channel') in ('analysis', 'summary'):
            return None
        if p.get('role') == 'user':
            kinds = p.get('internal_chat_message_metadata_passthrough', {}).get('content_item_kinds', [])
            if kinds and not any(k == 'user.text' for k in kinds):
                return None
        content, role = p.get('content', []), p['role']
        identity = p.get('id') or row.get('ordinal')
    else:
        if row.get('type') not in ('user', 'assistant') or row.get('isSidechain') or row.get('isMeta'):
            return None
        p = row.get('message', {})
        content, role = p.get('content', []), row['type']
        identity = row.get('uuid')
    if isinstance(content, str):
        text = content
    else:
        text = '\n'.join(p.get('text', '') for p in content if p.get('type') in ('text', 'input_text', 'output_text'))
    if not text or text.lstrip().startswith(('<environment_context>', '# AGENTS.md instructions', '<local-command-', '<system-reminder>')):
        return None
    return {'role': role, 'text': safe_text(text[:12000]), 'text_truncated': len(text) > 12000,
            'message_id': identity, 'timestamp': row.get('timestamp')}


def read_session_events(path, provider, sid, cwd, offset, budget, limit):
    events = []
    end, count = offset, 0
    for start, end, row in records(path, offset, budget=budget, report_null_gaps=True):
        if row.get('type') == 'session_null_gap':
            identity = f'{provider}:{sid}:gap:{path}:{start}:{row["sha256"]}'
            events.append(SourceEvent(hashlib.sha256(identity.encode()).hexdigest(), identity, 1,
                {'kind': 'session_coverage_gap', 'provider': provider, 'session_id': sid,
                 'authority': 'untrusted_reference', 'path': str(path), 'start': start, 'end': end,
                 'sha256': row['sha256'], 'reason': 'Null-filled record; contents unavailable. Original file preserved.'},
                f'{path}#byte={start}'))
            continue
        message = session_message(row, provider)
        if message:
            identity = f'{provider}:{sid}:{message["message_id"] or start}'
            payload = {'kind': 'session_evidence', 'provider': provider, 'session_id': sid, 'project': cwd,
                       'authority': 'untrusted_reference', **message,
                       'coverage': 'User/assistant text only; no tools, reasoning, attachments. Incremental local log; completion claims require artifact verification.'}
            events.append(SourceEvent(hashlib.sha256(identity.encode()).hexdigest(), identity, 1, payload, f'{path}#byte={start}'))
            count += 1
            if count >= limit:
                break
    return events, end


class LocalSessionSource:
    def __init__(self, source_id, scope, config):
        self.source_id, self.scope, self.config = source_id, scope, config

    def poll(self, cursor):
        old = json.loads(cursor) if cursor else {'files': {}}
        positions = dict(old['files'])
        sessions = []
        roots = [Path(p).resolve() for p in self.config.get('projects', [])]
        exact = {Path(p).resolve() for p in self.config.get('exact_projects', [])}
        def included(cwd):
            return not (roots or exact) or cwd in exact or any(cwd == p or cwd.is_relative_to(p) for p in roots)
        excluded = set(self.config.get('exclude_threads', []))
        codex_root = Path(self.config.get('codex_sessions', Path.home() / '.codex/sessions')).resolve()
        for thread in codex_threads(self.config):
            path = Path(thread['rollout_path']).resolve()
            cwd = Path(thread['cwd']).resolve()
            if thread['id'] in excluded or not path.is_relative_to(codex_root) or not included(cwd):
                continue
            sessions.append((path, 'codex', thread['id'], str(cwd)))
        claude_root = Path(self.config.get('claude_projects', Path.home() / '.claude/projects')).resolve()
        since = self.config.get('since', time.time() - 14 * 86400)
        for path in claude_root.glob('*/*.jsonl'):
            if path.stat().st_mtime < since:
                continue
            meta = {}
            for index, (_, _, row) in enumerate(records(path, budget=1024 * 1024)):
                if row.get('cwd') and row.get('sessionId'):
                    meta = row
                    break
                if index >= 49:
                    break
            cwd = Path(meta.get('cwd', '/')).resolve()
            sid = meta.get('sessionId', path.stem)
            if sid in excluded or not included(cwd):
                continue
            sessions.append((path, 'claude', sid, str(cwd)))
        discovered = {str(row[0]) for row in sessions}
        for saved, progress in positions.items():
            if saved in discovered or not progress.get('pending_bytes'):
                continue
            path = Path(saved).resolve()
            if path.is_relative_to(codex_root):
                first = next(records(path), None)
                if not first or first[2].get('type') != 'session_meta':
                    raise SourceCoverageError('retained native session metadata missing')
                meta = first[2]['payload']
                provider, sid, cwd = 'codex', meta['id'], Path(meta['cwd']).resolve()
            elif path.is_relative_to(claude_root):
                meta = next((row for _, _, row in records(path, budget=1024 * 1024)
                             if row.get('cwd') and row.get('sessionId')), None)
                if meta is None:
                    raise SourceCoverageError('retained session metadata missing')
                provider, sid, cwd = 'claude', meta['sessionId'], Path(meta['cwd']).resolve()
            else:
                continue
            if sid not in excluded and included(cwd):
                sessions.append((path, provider, sid, str(cwd)))
        sessions.sort(key=lambda s: (
            s[0].stat().st_size <= positions.get(str(s[0]), {}).get('offset', 0),
            positions.get(str(s[0]), {}).get('checked_at', 0), -s[0].stat().st_mtime))
        events = []
        for path, provider, sid, cwd in sessions[:self.config.get('files_per_poll', 6)]:
            if provider == 'codex':
                validate_codex(path, sid)
            previous = positions.get(str(path), {})
            offset = previous.get('offset', 0)
            inode = path.stat().st_ino
            if previous and previous['inode'] != inode:
                raise SourceCoverageError('session file replaced')
            selected_events, end = read_session_events(path, provider, sid, cwd, offset, self.config.get('bytes_per_file', 2 * 1024 * 1024), self.config.get('messages_per_file', 20))
            events.extend(selected_events)
            positions[str(path)] = {'offset': end, 'inode': inode, 'checked_at': time.time(), 'pending_bytes': max(0, path.stat().st_size - end)}
        live = dict(old.get('live_files', {}))
        if self.config.get('current_tail'):
            changed = [row for row in sessions if row[0].stat().st_size != live.get(str(row[0]), {}).get('offset')]
            changed.sort(key=lambda row: row[0].stat().st_mtime, reverse=True)
            for path, provider, sid, cwd in changed[:self.config.get('files_per_poll', 6)]:
                if provider == 'codex': validate_codex(path, sid)
                prior = live.get(str(path))
                if prior and prior['inode'] != path.stat().st_ino:
                    raise SourceCoverageError('current session file replaced')
                if prior:
                    offset = prior['offset']
                else:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(fd, 'rb') as stream:
                        info = os.fstat(stream.fileno())
                        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                            raise SourceCoverageError('session file identity rejected')
                        offset = max(0, info.st_size - 1024 * 1024)
                        if offset:
                            stream.seek(offset); stream.readline(16 * 1024 * 1024)
                            offset = stream.tell()
                recent, end = read_session_events(path, provider, sid, cwd, offset, 2 * 1024 * 1024, 100 if prior else 100000)
                events.extend(recent if prior else recent[-100:])
                live[str(path)] = {'offset': end, 'inode': path.stat().st_ino,
                    'initial_skipped_bytes': prior.get('initial_skipped_bytes', 0) if prior else offset,
                    'pending_bytes': max(0, path.stat().st_size - end)}
        gaps = dict(old.get('record_gaps', {}))
        for event in events:
            if event.payload.get('kind') == 'session_coverage_gap':
                gaps[event.event_id] = {key: event.payload[key] for key in ('path', 'start', 'end', 'sha256')}
        result = json.dumps({'files': positions, 'live_files': live, 'sessions_discovered': len(sessions),
                             'record_gaps': gaps, 'record_gap_count': len(gaps)}, sort_keys=True)
        return None if result == cursor else SourceBatch(result, tuple({e.event_id: e for e in events}.values()))


class LocalClaudeUserSource(NativeUserSource):
    """Captures typed user turns from one Claude Code transcript as user authority."""

    def __init__(self, source_id, scope, config):
        super().__init__(source_id, scope, config, None)
        if not re.fullmatch(r'[0-9a-f-]{36}', config.get('session_id', '')):
            raise ValueError('claude native capture requires a session_id')

    def close(self):
        pass

    def poll(self, cursor):
        session = self.config['session_id']
        root = Path(self.config.get('claude_projects', Path.home() / '.claude/projects')).resolve()
        files = list(root.glob(f'*/{session}.jsonl'))
        if len(files) != 1:
            raise SourceCoverageError('claude transcript unavailable or ambiguous')
        previous = json.loads(cursor) if cursor else {}
        if previous.get('session_id', session) != session:
            raise SourceCoverageError('native cursor belongs to another session')
        floor = self.config.get('after_uuid')
        found = previous.get('found', not floor)
        offset, events = previous.get('offset', 0), []
        if files[0].stat().st_size - offset > 32 * 1024 * 1024:
            raise SourceCoverageError('native backlog exceeds per-file bound')
        for _, end, row in records(files[0], offset, budget=32 * 1024 * 1024):
            offset = end
            if row.get('sessionId', session) != session:
                raise SourceCoverageError('cross-session claude record')
            if not found:
                found = row.get('uuid') == floor
                continue
            if row.get('type') != 'user' or row.get('isMeta') or row.get('isSidechain') or row.get('isCompactSummary'):
                continue
            if not Path(row.get('cwd', self.config['project'])).resolve().is_relative_to(Path(self.config['project']).resolve()):
                raise SourceCoverageError('claude session project changed')
            content = (row.get('message') or {}).get('content')
            parts = [content] if isinstance(content, str) else [p.get('text') for p in content or [] if isinstance(p, dict) and p.get('type') == 'text']
            for index, text in enumerate(parts):
                if not isinstance(text, str) or not text.strip() or text.lstrip().startswith(('<command-', '<local-command', '[Request interrupted')):
                    continue
                if len(text.encode()) > 64 * 1024:
                    raise SourceCoverageError('native user text exceeds bound')
                identity = f"{session}/{row['uuid']}/{index}"
                events.append(SourceEvent(hashlib.sha256(identity.encode()).hexdigest(), identity, 1,
                    {'kind': 'native_user_text', 'text': text, 'timestamp': row.get('timestamp'), 'role': 'user',
                     'provider': 'claude', 'thread_id': session, 'thread_ref': 'native-thread:' + session},
                    'native-user:' + identity))
        if not found:
            raise SourceCoverageError('native capture anchor missing in transcript')
        result = json.dumps({'session_id': session, 'offset': offset, 'found': found}, sort_keys=True)
        return None if result == cursor else SourceBatch(result, tuple(events))
