from __future__ import annotations

import argparse
import ctypes
from dataclasses import asdict
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import stat
import subprocess
import threading
import time
import uuid
from typing import Any, Callable
from zoneinfo import ZoneInfo

from pane_identity import process_identity

from .voice_switch_types import SwitchRefused, Target


UUID = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
SAFE_NOTICE_LABEL = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,119}$')
OWNERSHIP_STATES = {
    'unknown', 'no_owner', 'confirmed', 'transitioning', 'start_requested', 'conflict', 'uncertain'
}
NOTICE_KINDS = {'result', 'blocker'}
MAX_FRAME = 64 * 1024
RELEASE_SIGNAL = signal.SIGUSR1
SPEAKING_EVENTS = {
    'thread/realtime/transcript/delta', 'thread/realtime/transcript/done',
    'thread/realtime/item/started', 'thread/realtime/outputAudio/delta',
}
DEFAULT_NOTICE_POLICY = {
    'timezone': 'America/New_York', 'quiet_start_hour': 22, 'quiet_end_hour': 8,
    'cooldown_seconds': 600, 'speaking_grace_seconds': 4, 'voice_mode': 'aware',
}
_LIBC = ctypes.CDLL(None, use_errno=True)


# A pidfd names one process incarnation; it can never signal a later process that reuses the PID.
def pidfd_open(pid: int) -> int:
    if hasattr(os, 'pidfd_open'):
        return os.pidfd_open(pid)
    fd = _LIBC.syscall(434, pid, 0)
    if fd < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return fd


def pidfd_send_signal(fd: int, signum: int) -> None:
    if hasattr(signal, 'pidfd_send_signal'):
        signal.pidfd_send_signal(fd, signum)
        return
    if _LIBC.syscall(424, fd, int(signum), None, 0) < 0:
        error = ctypes.get_errno()
        if error == 3:
            raise ProcessLookupError(error, os.strerror(error))
        raise OSError(error, os.strerror(error))


def _start_ticks(pid: int | str) -> str:
    return (Path('/proc') / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()[19]


def _descendant_processes(pid: int | str) -> list[Path]:
    children: dict[str, list[Path]] = {}
    for process in Path('/proc').iterdir():
        if not process.name.isdigit():
            continue
        try:
            parent = process.joinpath('stat').read_text().rsplit(')', 1)[1].split()[1]
        except (OSError, IndexError):
            continue
        children.setdefault(parent, []).append(process)
    found = []
    pending = [str(pid)]
    while pending:
        current = pending.pop()
        process = Path('/proc') / current
        found.append(process)
        descendants = children.get(current, [])
        pending.extend(child.name for child in descendants)
    return found


class Registry:
    def __init__(self, targets: list[Target]):
        if not targets:
            raise ValueError('at least one voice target is required')
        self.targets = {target.key: target for target in targets}
        if len(self.targets) != len(targets):
            raise ValueError('voice target keys must be unique')
        self.names: dict[str, str] = {}
        for target in targets:
            if not UUID.fullmatch(target.thread_id):
                raise ValueError(f'invalid thread id for {target.key}')
            if target.backend_mode not in {'shared', 'standalone'}:
                raise ValueError(f'invalid backend mode for {target.key}')
            if target.voice_key != 'F8':
                raise ValueError('only the verified Codex 0.167.0 F8 voice shortcut is supported')
            for name in (target.key, target.label, *target.aliases):
                normalized = self._normalize(name)
                if not normalized or (normalized in self.names and self.names[normalized] != target.key):
                    raise ValueError(f'duplicate or empty target name: {name!r}')
                self.names[normalized] = target.key

    @staticmethod
    def _normalize(value: str) -> str:
        return ' '.join(value.casefold().split())

    def resolve(self, requested: str) -> Target:
        key = self.names.get(self._normalize(requested))
        if key is None:
            raise SwitchRefused(
                'unknown_target', 'The requested conversation is not registered.',
                candidates=[target.label for target in self.targets.values()],
            )
        target = self.targets[key]
        return target


class StateStore:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path = path
        self.clock = clock
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS voice_state (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                generation INTEGER NOT NULL,
                ownership TEXT NOT NULL,
                owner_key TEXT,
                return_stack TEXT NOT NULL,
                pending TEXT,
                last_backend_seq INTEGER NOT NULL,
                last_media_seq INTEGER NOT NULL,
                detail TEXT,
                media_process TEXT,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS voice_transitions (
                generation INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                source_key TEXT,
                target_key TEXT NOT NULL,
                state TEXT NOT NULL,
                detail TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS voice_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS voice_notices (
                notice_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                label TEXT NOT NULL,
                state TEXT NOT NULL,
                expires_at REAL NOT NULL,
                target_key TEXT,
                detail TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
        ''')
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(voice_state)')}
        if 'media_process' not in columns:
            self.db.execute('ALTER TABLE voice_state ADD COLUMN media_process TEXT')
        notice_columns = {row[1] for row in self.db.execute('PRAGMA table_info(voice_notices)')}
        if 'voice_state' not in notice_columns:
            self.db.execute("ALTER TABLE voice_notices ADD COLUMN voice_state TEXT NOT NULL DEFAULT 'none'")
        now = self.clock()
        self.db.execute(
            '''INSERT OR IGNORE INTO voice_state
               (singleton,generation,ownership,owner_key,return_stack,pending,last_backend_seq,
                last_media_seq,detail,media_process,updated_at)
               VALUES (1,0,'unknown',NULL,'[]',NULL,0,0,NULL,NULL,?)''',
            (now,),
        )

    def close(self) -> None:
        self.db.close()

    def load(self) -> dict[str, Any]:
        row = self.db.execute('SELECT * FROM voice_state WHERE singleton=1').fetchone()
        result = dict(row)
        result['return_stack'] = json.loads(result['return_stack'])
        result['pending'] = json.loads(result['pending']) if result['pending'] else None
        result['detail'] = json.loads(result['detail']) if result['detail'] else None
        return result

    def save(self, state: dict[str, Any]) -> None:
        if state['ownership'] not in OWNERSHIP_STATES:
            raise ValueError('invalid ownership state')
        self.db.execute(
            '''UPDATE voice_state SET generation=?,ownership=?,owner_key=?,return_stack=?,pending=?,
               last_backend_seq=?,last_media_seq=?,detail=?,media_process=?,updated_at=? WHERE singleton=1''',
            (
                state['generation'], state['ownership'], state.get('owner_key'),
                json.dumps(state['return_stack'], separators=(',', ':')),
                json.dumps(state.get('pending'), separators=(',', ':')) if state.get('pending') else None,
                state['last_backend_seq'], state['last_media_seq'],
                json.dumps(state.get('detail'), separators=(',', ':')) if state.get('detail') else None,
                state.get('media_process'),
                self.clock(),
            ),
        )

    def begin(self, kind: str, source_key: str | None, target_key: str,
              backend_seq: int, media_seq: int) -> dict[str, Any]:
        state = self.load()
        state['generation'] += 1
        pending = {
            'generation': state['generation'], 'kind': kind, 'source_key': source_key,
            'target_key': target_key, 'stage': 'admitted', 'backend_after': backend_seq,
            'media_after': media_seq, 'source_media': state.get('media_process'),
        }
        state.update(ownership='transitioning', pending=pending, detail=None)
        self.save(state)
        now = self.clock()
        self.db.execute(
            'INSERT INTO voice_transitions VALUES (?,?,?,?,?,?,?,?)',
            (state['generation'], kind, source_key, target_key, 'admitted', None, now, now),
        )
        return state

    def transition(self, state: dict[str, Any], transition_state: str,
                   detail: dict[str, Any] | None = None) -> None:
        self.save(state)
        self.db.execute(
            'UPDATE voice_transitions SET state=?,detail=?,updated_at=? WHERE generation=?',
            (transition_state, json.dumps(detail, separators=(',', ':')) if detail else None,
             self.clock(), state['generation']),
        )

    def recover(self) -> None:
        state = self.load()
        if state['ownership'] in {'confirmed', 'transitioning', 'start_requested'} or state['pending']:
            state.update(
                ownership='unknown', owner_key=None, pending=None,
                media_process=None,
                detail={'reason': 'controller_restart_requires_reconciliation'},
            )
            self.save(state)

    def initialize_no_owner(self) -> dict[str, Any]:
        state = self.load()
        if state['ownership'] == 'transitioning':
            raise SwitchRefused('transition_active', 'A voice transition is active.')
        state.update(
            generation=state['generation'] + 1, ownership='no_owner', owner_key=None,
            pending=None, media_process=None,
            detail={'declared_by': 'host', 'precondition': 'no voice active'},
        )
        self.save(state)
        return state

    def notice(self, notice_id: str) -> dict[str, Any] | None:
        row = self.db.execute('SELECT * FROM voice_notices WHERE notice_id=?', (notice_id,)).fetchone()
        return dict(row) if row else None

    def add_notice(self, notice_id: str, kind: str, label: str, expires_at: float,
                   detail: dict[str, Any]) -> dict[str, Any]:
        now = self.clock()
        self.db.execute(
            '''INSERT INTO voice_notices
               (notice_id,kind,label,state,expires_at,target_key,detail,created_at,updated_at,voice_state)
               VALUES (?,?,?,'pending',?,NULL,?,?,?,'none')''',
            (notice_id, kind, label, expires_at, json.dumps(detail, separators=(',', ':')), now, now),
        )
        return self.notice(notice_id)

    def setting(self, key: str, default: Any = None) -> Any:
        row = self.db.execute('SELECT value FROM voice_settings WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        self.db.execute('INSERT OR REPLACE INTO voice_settings VALUES (?,?)', (key, json.dumps(value)))

    def set_voice_state(self, notice_ids: list[str], voice_state: str) -> None:
        self.db.executemany(
            'UPDATE voice_notices SET voice_state=?,updated_at=? WHERE notice_id=?',
            [(voice_state, self.clock(), notice_id) for notice_id in notice_ids],
        )

    def notices_awaiting_voice(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM voice_notices WHERE voice_state='awaiting_gap' ORDER BY created_at",
        )]

    def update_notice(self, notice_id: str, state: str, target_key: str | None = None,
                      detail: dict[str, Any] | None = None) -> dict[str, Any]:
        self.db.execute(
            'UPDATE voice_notices SET state=?,target_key=?,detail=?,updated_at=? WHERE notice_id=?',
            (state, target_key, json.dumps(detail, separators=(',', ':')) if detail else None,
             self.clock(), notice_id),
        )
        return self.notice(notice_id)


class ExclusiveProcessLock:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        self.path = path
        self.file = path.open('a+')
        os.chmod(path, 0o600)
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            self.file.close()
            raise SwitchRefused(
                'controller_active', 'Another voice controller already owns the process lock.',
            ) from error

    def close(self) -> None:
        fcntl.flock(self.file, fcntl.LOCK_UN)
        self.file.close()


class CodexAppServer:
    def __init__(self, socket_path: Path, timeout: float = 10):
        from websockets.sync.client import unix_connect

        info = socket_path.stat()
        if not stat.S_ISSOCK(info.st_mode):
            raise ValueError('backend path is not a Unix socket')
        self.socket_path = socket_path.resolve()
        self.socket_identity = (info.st_dev, info.st_ino, info.st_uid)
        self.timeout = timeout
        self.ws = unix_connect(str(socket_path), uri='ws://localhost/', open_timeout=timeout)
        self.condition = threading.Condition()
        self.responses: dict[int, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.active: set[str] = set()
        self.speaking: dict[str, float] = {}
        self.connected = True
        self.number = 0
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.call('initialize', {'clientInfo': {'name': 'jev_voice_switch', 'version': '1'},
                                 'capabilities': {'experimentalApi': True}})
        self.ws.send(json.dumps({'method': 'initialized'}))

    @property
    def sequence(self) -> int:
        with self.condition:
            return len(self.events)

    def _read(self) -> None:
        try:
            for raw in self.ws:
                message = json.loads(raw)
                with self.condition:
                    if 'id' in message and ('result' in message or 'error' in message):
                        self.responses[message['id']] = message
                    elif 'method' in message:
                        message['_seq'] = len(self.events) + 1
                        message['_at'] = time.monotonic()
                        self.events.append(message)
                        thread_id = message.get('params', {}).get('threadId')
                        if message['method'] == 'thread/realtime/started' and thread_id:
                            self.active.add(thread_id)
                        elif message['method'] == 'thread/realtime/closed' and thread_id:
                            self.active.discard(thread_id)
                        elif message['method'] in SPEAKING_EVENTS and thread_id:
                            self.speaking[thread_id] = message['_at']
                    self.condition.notify_all()
        except Exception:
            pass
        finally:
            # Events after a disconnect are unobservable, so every later decision must fail closed.
            with self.condition:
                self.connected = False
                self.condition.notify_all()

    def _check_socket(self) -> None:
        info = self.socket_path.stat()
        if (info.st_dev, info.st_ino, info.st_uid) != self.socket_identity:
            raise SwitchRefused('backend_replaced', 'The configured app-server socket was replaced.')

    def call(self, method: str, params: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        if not self.connected:
            raise SwitchRefused('backend_disconnected', 'The controller lost its app-server subscription.')
        self._check_socket()
        with self.condition:
            self.number += 1
            ident = self.number
        self.ws.send(json.dumps({'id': ident, 'method': method, 'params': params}))
        deadline = time.monotonic() + (timeout or self.timeout)
        with self.condition:
            while ident not in self.responses:
                if not self.connected:
                    raise TimeoutError(method)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(method)
                self.condition.wait(remaining)
            response = self.responses.pop(ident)
        if 'error' in response:
            raise SwitchRefused('backend_rejected', 'The shared app-server rejected the request.', method=method)
        return response['result']

    def wait(self, method: str, thread_id: str, after: int, timeout: float) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        with self.condition:
            while True:
                event = next((event for event in self.events if event['_seq'] > after
                              and event['method'] == method
                              and event.get('params', {}).get('threadId') == thread_id), None)
                if event:
                    return event
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not self.connected:
                    return None
                self.condition.wait(remaining)

    def validate(self, target: Target) -> dict[str, Any]:
        loaded = self.call('thread/loaded/list', {})['data']
        if target.thread_id not in loaded:
            raise SwitchRefused(
                'destination_unavailable',
                f'{target.label} is not loaded by the configured shared app-server.',
                target=target.label,
            )
        thread = self.call('thread/resume', {
            'threadId': target.thread_id, 'excludeTurns': True,
        })['thread']
        if thread.get('id') != target.thread_id or os.path.realpath(thread.get('cwd', '')) != os.path.realpath(target.cwd):
            raise SwitchRefused('thread_identity_changed', 'The registered thread identity or project changed.')
        if thread.get('status', {}).get('type') == 'notLoaded' or thread.get('canAcceptDirectInput') is not True:
            raise SwitchRefused(
                'destination_unavailable',
                f'{target.label} is visible as history but has no interactive writer on the shared backend.',
                target=target.label,
            )
        return thread

    def inject_notice(self, target: Target, text: str) -> None:
        self.call('thread/inject_items', {'threadId': target.thread_id, 'items': [{
            'type': 'message', 'role': 'developer', 'content': [{'type': 'input_text', 'text': text}],
        }]})

    def voice_notice(self, target: Target, text: str, speak: bool) -> None:
        if speak:
            self.call('thread/realtime/appendSpeech', {'threadId': target.thread_id, 'text': text})
        else:
            self.call('thread/realtime/appendText', {
                'threadId': target.thread_id, 'role': 'developer', 'text': text,
            })

    def last_speaking(self, target: Target) -> float | None:
        with self.condition:
            return self.speaking.get(target.thread_id)

    def close(self) -> None:
        self.ws.close()


class TmuxVoiceDriver:
    def __init__(self, expected_version: str = 'codex-cli 0.167.0',
                 runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
                 identity: Callable[..., dict[str, Any]] = process_identity):
        self.runner = runner
        self.identity = identity
        observed = runner(['codex', '--version'], capture_output=True, text=True, timeout=5)
        if observed.returncode or observed.stdout.strip() != expected_version:
            raise ValueError(f'voice shortcut is not verified for {observed.stdout.strip() or "this Codex version"}')

    def _tmux(self, target: Target, *arguments: str) -> str:
        result = self.runner(
            ['tmux', '-S', target.tmux_socket, *arguments], capture_output=True, text=True, timeout=5,
        )
        if result.returncode:
            raise SwitchRefused('pane_unavailable', 'The registered tmux pane is unavailable.')
        return result.stdout.rstrip('\n')

    def validate(self, target: Target) -> dict[str, Any]:
        fields = self._tmux(
            target, 'display-message', '-p', '-t', target.pane_id,
            '#{window_id}\t#{pane_id}\t#{pane_pid}\t#{pane_title}\t#{pane_current_command}',
        ).split('\t')
        if len(fields) != 5:
            raise SwitchRefused('pane_identity_changed', 'The pane identity response was incomplete.')
        window_id, pane_id, pid, title, command = fields
        if (window_id, pane_id, command) != (target.window_id, target.pane_id, 'codex'):
            raise SwitchRefused('pane_identity_changed', 'The registered pane no longer hosts Codex.')
        observed = self.identity(pid, title=title, codex_home=Path(target.codex_home))
        if observed.get('thread_id') != target.thread_id or observed.get('process') != target.process:
            raise SwitchRefused('pane_identity_changed', 'The pane process or conversation identity changed.')
        return {'pid': int(pid), **observed}

    def start(self, target: Target) -> None:
        self.validate(target)
        # After validation the key may already be accepted, so every failure here is ambiguous.
        result = self.runner(
            ['tmux', '-S', target.tmux_socket, 'send-keys', '-t', target.pane_id, target.voice_key],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode:
            raise RuntimeError('voice key submission was not confirmed')

    def stop_native(self, target: Target, identity: str) -> None:
        self.validate(target)
        if self.active_media_processes(target) != {identity}:
            raise SwitchRefused('source_media_changed', 'The captured native voice helper is not the sole current owner.')
        self._tmux(target, 'send-keys', '-t', target.pane_id, target.voice_key)

    def focus(self, target: Target) -> None:
        self.validate(target)
        self._tmux(target, 'select-window', '-t', f'{target.tmux_session}:{target.window_id}')
        self._tmux(target, 'select-pane', '-t', target.pane_id)

    def owns_process(self, target: Target, pid: int, started: str) -> bool:
        live = self.validate(target)
        try:
            stat_text = (Path('/proc') / str(pid) / 'stat').read_text()
            actual_started = stat_text.rsplit(')', 1)[1].split()[19]
        except OSError:
            return False
        if actual_started != started:
            return False
        return any(path.name == str(pid) for path in _descendant_processes(live['pid']))

    def matches_telemetry(self, target: Target, event: dict[str, Any],
                          require_alive: bool = True) -> bool:
        live = self.validate(target)
        if event.get('_media_helper') is not True or live['process'] not in (event.get('_ancestry') or []):
            return False
        identity = f"{event['pid']}:{event['started']}"
        if require_alive and identity not in self.active_media_processes(target):
            return False
        return True

    def active_media_processes(self, target: Target) -> set[str]:
        live = self.validate(target)
        active, parents = {}, {}
        for process in _descendant_processes(live['pid']):
            try:
                fields = (process / 'stat').read_text().rsplit(')', 1)[1].split()
                parents[process.name] = fields[1]
                arguments = [os.fsdecode(value) for value in (process / 'cmdline').read_bytes().split(b'\0')
                             if value]
                if any(Path(value).name in {
                        'codex-voice-host', 'codex_voice_launcher.py', 'VoicePushToTalk.exe'
                } for value in arguments[:3]):
                    active[process.name] = f'{process.name}:{fields[19]}'
            except OSError:
                continue
        roots = set()
        for pid, identity in active.items():
            parent, seen = parents.get(pid), set()
            while parent and parent not in seen and parent not in active:
                seen.add(parent)
                parent = parents.get(parent)
            if parent not in active:
                roots.add(identity)
        return roots


class MediaTelemetry:
    def __init__(self, socket_path: Path):
        self.socket_path = socket_path
        socket_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(socket_path.parent, 0o700)
        if socket_path.exists():
            socket_path.unlink()
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        self.socket.bind(str(socket_path))
        os.chmod(socket_path, 0o600)
        self.condition = threading.Condition()
        self.events: list[dict[str, Any]] = []
        self.handles: dict[str, int] = {}
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    @property
    def sequence(self) -> int:
        with self.condition:
            return len(self.events)

    def _read(self) -> None:
        import struct as struct_module

        while True:
            try:
                data, ancdata, _flags, _address = self.socket.recvmsg(4096, socket.CMSG_SPACE(12))
            except OSError:
                return
            credentials = next((struct_module.unpack('3i', value) for level, kind, value in ancdata
                                if level == socket.SOL_SOCKET and kind == socket.SCM_CREDENTIALS), None)
            try:
                event = json.loads(data)
                if (not credentials or credentials[1] != os.getuid() or event.get('pid') != credentials[0]
                        or event.get('event') not in {'ready', 'closed'}
                        or not isinstance(event.get('started'), str)):
                    continue
            except (json.JSONDecodeError, TypeError):
                continue
            ancestry = []
            current = event['pid']
            while current > 1:
                try:
                    process = Path('/proc') / str(current)
                    stat_text = (process / 'stat').read_text()
                    started = stat_text.rsplit(')', 1)[1].split()[19]
                    ancestry.append(f'{current}:{started}')
                    current = int(next(line.split()[1] for line in (process / 'status').read_text().splitlines()
                                       if line.startswith('PPid:')))
                except (OSError, ValueError, StopIteration):
                    break
            event['_ancestry'] = ancestry
            try:
                arguments = [os.fsdecode(value) for value in
                             (Path('/proc') / str(event['pid']) / 'cmdline').read_bytes().split(b'\0')
                             if value]
                event['_media_helper'] = any(Path(value).name in {
                    'codex-voice-host', 'codex_voice_launcher.py', 'VoicePushToTalk.exe'
                } for value in arguments[:3])
            except OSError:
                event['_media_helper'] = False
            identity = f"{event['pid']}:{event['started']}"
            if event['event'] == 'ready' and event['_media_helper']:
                self._bind_handle(event['pid'], identity)
            elif event['event'] == 'closed':
                self._drop_handle(identity)
            with self.condition:
                event['_seq'] = len(self.events) + 1
                event['_at'] = time.monotonic()
                self.events.append(event)
                self.condition.notify_all()

    def wait(self, kind: str, target: Target, after: int, timeout: float,
             driver: TmuxVoiceDriver) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        checked: set[int] = set()
        with self.condition:
            while True:
                candidates = [event for event in self.events
                              if event['_seq'] > after and event['event'] == kind
                              and event['_seq'] not in checked]
                for event in candidates:
                    checked.add(event['_seq'])
                    matches = (driver.matches_telemetry(
                        target, event, require_alive=kind != 'closed',
                    ) if hasattr(driver, 'matches_telemetry')
                        else driver.owns_process(target, event['pid'], event['started']))
                    if matches:
                        return event
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.condition.wait(remaining)

    def _bind_handle(self, pid: int, identity: str) -> None:
        try:
            fd = pidfd_open(pid)
        except OSError:
            return
        try:
            bound = _start_ticks(pid) == identity.split(':', 1)[1]
        except (OSError, IndexError):
            bound = False
        if not bound:
            os.close(fd)
            return
        with self.condition:
            stale = [key for key in self.handles if key != identity and self.process_gone(key)]
            closing = [self.handles.pop(key) for key in stale]
            previous = self.handles.pop(identity, None)
            self.handles[identity] = fd
        for handle in [*closing, *([previous] if previous is not None else [])]:
            os.close(handle)

    def _drop_handle(self, identity: str) -> None:
        with self.condition:
            fd = self.handles.pop(identity, None)
        if fd is not None:
            os.close(fd)

    def release(self, target: Target, identity: str) -> None:
        """Ask exactly the confirmed media incarnation to close; any failure means nothing was signalled."""
        with self.condition:
            bound = self.handles.get(identity)
            if bound is None:
                raise SwitchRefused('source_media_changed', 'No bound handle exists for the confirmed media process.',
                                    target=target.label)
            fd = os.dup(bound)
        try:
            pidfd_send_signal(fd, RELEASE_SIGNAL)
        except OSError as error:
            raise SwitchRefused('source_media_changed', 'The confirmed media process is no longer running.',
                                target=target.label) from error
        finally:
            os.close(fd)

    @staticmethod
    def process_gone(identity: str) -> bool:
        try:
            pid_text, expected = identity.split(':', 1)
            stat_text = (Path('/proc') / pid_text / 'stat').read_text()
            observed = stat_text.rsplit(')', 1)[1].split()[19]
            return observed != expected
        except (OSError, ValueError, IndexError):
            return True

    def close(self) -> None:
        self.socket.close()
        with self.condition:
            handles, self.handles = list(self.handles.values()), {}
        for fd in handles:
            os.close(fd)
        try:
            self.socket_path.unlink()
        except FileNotFoundError:
            pass


class VoiceSwitchController:
    def __init__(self, registry: Registry, store: StateStore, backend: Any, driver: Any,
                 media: Any, *, timeout: float = 10, clock: Callable[[], float] = time.time,
                 recover: bool = True, home: str | None = None,
                 notice_policy: dict[str, Any] | None = None,
                 schedule: Callable[[float, Callable[[], None]], None] | None = None,
                 intent_guard=None):
        self.registry = registry
        self.store = store
        self.backend = backend
        self.driver = driver
        self.media = media
        self.timeout = timeout
        self.clock = clock
        self.lock = threading.RLock()
        self.intent_guard = intent_guard
        self.home = registry.targets[home or next(iter(registry.targets))]
        if getattr(driver, 'native_telemetry', None) and self.home.backend_mode == 'shared':
            backend.validate(self.home)
        self.notice_policy = {**DEFAULT_NOTICE_POLICY, **(notice_policy or {})}
        if self.notice_policy['voice_mode'] not in {'aware', 'speak'}:
            raise ValueError('voice_mode must be aware or speak')
        self.schedule = schedule or self._timer
        self.alert_due: float | None = None
        self.context_subscription = str(uuid.uuid4())
        self.last_context_notice: float | None = None
        self.last_voice_notice: float | None = None
        if recover:
            self.store.recover()

    @staticmethod
    def _timer(delay: float, callback: Callable[[], None]) -> None:
        timer = threading.Timer(delay, callback)
        timer.daemon = True
        timer.start()

    def _require_backend(self) -> None:
        if getattr(self.backend, 'connected', True):
            return
        state = self.store.load()
        if state['ownership'] != 'unknown' or (state.get('detail') or {}).get('reason') != 'backend_disconnected':
            state.update(ownership='unknown', owner_key=None, pending=None, media_process=None,
                         detail={'reason': 'backend_disconnected'})
            self.store.save(state)
        raise SwitchRefused(
            'backend_disconnected',
            'The controller lost its app-server subscription; restart it and re-declare known-empty voice.',
        )

    def register_target(self, value: dict[str, Any]) -> dict[str, Any]:
        target = _target_from_dict(value)
        with self.lock:
            self._require_backend()
            Registry([target]).resolve(target.key)
            existing = self.registry.targets.get(target.key)
            if existing is not None and existing != target:
                raise SwitchRefused('target_binding_changed', 'An existing target binding cannot be replaced.')
            for other in self.registry.targets.values():
                if other.key != target.key and (other.thread_id == target.thread_id or
                        (other.tmux_socket, other.pane_id) == (target.tmux_socket, target.pane_id)):
                    raise SwitchRefused('duplicate_target_identity', 'That conversation or pane is already registered.')
            targets = [*self.registry.targets.values(), *([] if existing else [target])]
            prospective = Registry(targets)
            if target.backend_mode == 'shared':
                self.backend.validate(target)
            elif not getattr(self.driver, 'native_telemetry', None):
                raise SwitchRefused('native_telemetry_unavailable', 'Standalone voice needs native readiness telemetry.')
            self.driver.validate(target)
            if existing is None:
                admitted = self.store.setting('registered_targets', [])
                self.store.set_setting('registered_targets', [*admitted, asdict(target)])
                self.registry = prospective
            return {'result': 'already_registered' if existing else 'registered',
                    'target': target.label, 'voice_changed': False}

    def initialize_no_owner(self, known_empty: bool = False) -> dict[str, Any]:
        with self.lock:
            self._require_backend()
            if known_empty is not True:
                raise SwitchRefused(
                    'known_empty_required',
                    'Codex cannot enumerate calls that predate subscription; explicit known-empty bootstrap is required.',
                )
            if self.backend.active:
                raise SwitchRefused(
                    'out_of_band_voice', 'The app-server reports active realtime sessions; none were stopped.',
                    active_threads=sorted(self.backend.active),
                )
            active_media = self._active_media()
            if active_media:
                raise SwitchRefused(
                    'out_of_band_voice', 'A registered CLI pane already owns a media helper; none were stopped.',
                    active_targets=sorted(active_media),
                )
            state = self.store.initialize_no_owner()
            state['detail'] = {
                'declared_by': 'host',
                'precondition': 'explicit_known_empty_after_controller_subscription',
            }
            self.store.save(state)
            return self._public(state)

    def _active_media(self) -> dict[str, set[str]]:
        inspect = getattr(self.driver, 'active_media_processes', None)
        if not inspect:
            return {}
        return {
            target.key: processes
            for target in self.registry.targets.values()
            if target.backend_mode == 'shared' and (processes := inspect(target))
        }

    def _public(self, state: dict[str, Any]) -> dict[str, Any]:
        owner = self.registry.targets.get(state.get('owner_key'))
        pending = state.get('pending')
        return {
            'status': state['ownership'], 'generation': state['generation'],
            'owner': owner.label if owner else None,
            'ownership_scope': ('native_media_only' if owner and owner.backend_mode == 'standalone' else 'shared_backend'),
            'return_to': [self.registry.targets[key].label for key in state['return_stack']],
            'pending': ({key: value for key, value in pending.items()
                         if key not in {
                             'backend_after', 'media_after', 'start_after', 'start_media_after',
                             'source_media',
                         }} if pending else None),
            'detail': state.get('detail'),
        }

    def status(self) -> dict[str, Any]:
        with self.lock:
            if not getattr(self.backend, 'connected', True):
                try:
                    self._require_backend()
                except SwitchRefused:
                    pass
                result = self._public(self.store.load())
                result['active_realtime_threads'] = []
                return result
            self._reconcile_late_start()
            state = self._reconcile_out_of_band()
            result = self._public(state)
            result['active_realtime_threads'] = sorted(self.backend.active)
            if state.get('owner_key') and hasattr(self.driver, 'audio_controls_status'):
                result['audio'] = self.driver.audio_controls_status(self.registry.targets[state['owner_key']])
                session = result['audio'].get('session_id')
                starts = [e for e in self._started_events(0) if e['params'].get('realtimeSessionId') == session
                          and e['params'].get('threadId') == self.home.thread_id]
                if state['ownership'] == 'confirmed' and state['owner_key'] == self.home.key and len(starts) == 1:
                    result['context_fence'] = {'subscription_id': self.context_subscription,
                                               'start_sequence': starts[0]['_seq'], 'thread_id': self.home.thread_id}
            return result

    def audio_controls(self, generation: int, session_id: str, helper_identity: str,
                       controls: dict[str, bool]) -> dict[str, Any]:
        if (type(generation) is not int or not isinstance(session_id, str)
                or not isinstance(helper_identity, str) or not isinstance(controls, dict)
                or not controls or set(controls) - {'microphoneMuted', 'speakerSuppressed'}
                or any(type(value) is not bool for value in controls.values())):
            raise SwitchRefused('invalid_request', 'Invalid audio controls or owner fence.')
        with self.lock:
            self._require_backend()
            state = self._reconcile_out_of_band()
            if state['ownership'] != 'confirmed' or state['generation'] != generation:
                raise SwitchRefused('stale_audio_control', 'The requested call is no longer confirmed.')
            if not hasattr(self.driver, 'set_audio_controls'):
                raise SwitchRefused('unsupported_audio_control', 'Runtime controls require guarded media.')
            target = self.registry.targets[state['owner_key']]
            audio = self.driver.set_audio_controls(target, session_id, helper_identity, controls)
            return {**self._public(state), 'audio': audio, 'result': 'audio_controls_applied'}

    def publish_context(self, generation, session_id, helper_identity, subscription_id,
                        start_sequence, thread_id, text):
        if (type(generation) is not int or type(start_sequence) is not int
                or not isinstance(text, str) or not text or len(text.encode()) > 20000):
            raise SwitchRefused('invalid_request', 'Invalid bounded context or owner fence.')
        with self.lock:
            self._require_backend()
            expected = {'subscription_id': subscription_id, 'start_sequence': start_sequence,
                        'thread_id': thread_id}

            def require_current():
                state = self.status()
                audio = state.get('audio') or {}
                if (state['status'] != 'confirmed' or state['generation'] != generation
                        or state.get('context_fence') != expected or thread_id != self.home.thread_id
                        or audio.get('session_id') != session_id or audio.get('helper_identity') != helper_identity
                        or audio.get('uncertain')):
                    raise SwitchRefused('stale_context', 'Exact observed home realtime ownership is not confirmed.')

            require_current()
            self.driver.validate(self.home)
            require_current()
            self.backend.validate(self.home)
            require_current()
            check = getattr(self.backend, '_check_socket', None)
            if check:
                check()
                require_current()
            if self.store.setting('notices_held', False) or self._quiet_now():
                return {'status': 'held', 'reason': 'user_hold_or_quiet_hours'}
            speaking = getattr(self.backend, 'last_speaking', lambda target: None)(self.home)
            now = time.monotonic()
            if speaking is None or now - speaking < self.notice_policy['speaking_grace_seconds']:
                return {'status': 'held', 'reason': 'activity_unknown_or_recent'}
            if self.last_context_notice is not None and now - self.last_context_notice < self.notice_policy['cooldown_seconds']:
                return {'status': 'held', 'reason': 'cooldown'}
            digest = hashlib.sha256(text.encode()).hexdigest()
            receipt = self.store.setting('native_context_receipt', {})
            if receipt.get('session_id') == session_id and (receipt.get('digest') == digest
                    or receipt.get('status') in ('sending', 'uncertain')):
                return {**receipt, 'status': 'uncertain' if receipt['status'] == 'sending' else receipt['status'],
                        'replayed': True, 'heard': 'unknown'}
            receipt = {'session_id': session_id, 'digest': digest, 'status': 'sending'}
            self.store.set_setting('native_context_receipt', receipt)
            try:
                require_current()
                self.backend.call('thread/realtime/appendText', {
                    'threadId': thread_id, 'role': 'developer', 'text': text})
                require_current()
                receipt['status'] = 'context_submitted'
            except Exception:
                receipt['status'] = 'uncertain'
            self.store.set_setting('native_context_receipt', receipt)
            self.last_context_notice = now
            return {**receipt, 'heard': 'unknown', 'replayed': False}

    def start(self, requested: str) -> dict[str, Any]:
        return self._move('start', None, self.registry.resolve(requested))

    def switch(self, requested: str, purpose: str = '') -> dict[str, Any]:
        if not isinstance(purpose, str) or len(purpose) > 240:
            raise SwitchRefused('invalid_request', 'Switch purpose must be at most 240 characters.')
        target = self.registry.resolve(requested)
        with self.lock:
            self._require_backend()
            self._reconcile_late_start()
            state = self._reconcile_out_of_band()
            if state['ownership'] != 'confirmed' or not state.get('owner_key'):
                raise SwitchRefused('owner_unconfirmed', 'Voice ownership is not confirmed; no conversation was stopped.')
            if state['owner_key'] == target.key:
                return {**self._public(state), 'result': 'already_there'}
            source = self.registry.targets[state['owner_key']]
            return self._move('switch', source, target)

    def return_(self) -> dict[str, Any]:
        with self.lock:
            self._require_backend()
            self._reconcile_late_start()
            state = self._reconcile_out_of_band()
            if state['ownership'] != 'confirmed' or not state.get('owner_key'):
                raise SwitchRefused('owner_unconfirmed', 'Voice ownership is not confirmed; no conversation was stopped.')
            if not state['return_stack']:
                raise SwitchRefused('nothing_to_return_to', 'There is no committed return target.')
            source = self.registry.targets[state['owner_key']]
            target = self.registry.targets[state['return_stack'][-1]]
            return self._move('return', source, target)

    def _reconcile_out_of_band(self) -> dict[str, Any]:
        state = self.store.load()
        if state['pending']:
            return state
        newer = [event for event in self.backend.events if event['_seq'] > state['last_backend_seq']]
        if (getattr(self.driver, 'guarded_transport', False)
                and state['ownership'] == 'confirmed' and state.get('owner_key')
                and state.get('media_process') not in self.driver.active_media_processes(
                    self.registry.targets[state['owner_key']])):
            state.update(ownership='unknown', owner_key=None, media_process=None,
                         detail={'reason': 'owned_media_closed'})
            self.store.save(state)
        if not newer:
            return self._admit_native_home(state)
        state['last_backend_seq'] = max(event['_seq'] for event in newer)
        started = [event for event in newer if event['method'] == 'thread/realtime/started']
        closed = [event for event in newer if event['method'] == 'thread/realtime/closed']
        owner = self.registry.targets.get(state.get('owner_key'))
        if started:
            if owner and getattr(self.driver, 'guarded_transport', False):
                self.driver.discard_media(owner, identity=state.get('media_process'))
            state.update(
                ownership='conflict', owner_key=None, media_process=None,
                detail={'reason': 'out_of_band_start',
                        'threads': sorted({event['params']['threadId'] for event in started})},
            )
        elif owner and any(event['params'].get('threadId') == owner.thread_id for event in closed):
            state.update(
                ownership='unknown', owner_key=None, media_process=None,
                detail={'reason': 'owner_closed_out_of_band'},
            )
        self.store.save(state)
        return self._admit_native_home(state)

    def _admit_native_home(self, state):
        admit = getattr(self.driver, 'admit_native', None)
        if (not admit or state.get('pending') or state['ownership'] == 'confirmed'
                or self.backend.active != {self.home.thread_id}):
            return state
        starts = self._started_events(0)
        if not starts or starts[-1]['params'].get('threadId') != self.home.thread_id:
            return state
        start = starts[-1]
        if any(e['_seq'] > start['_seq'] and e['method'] in ('thread/realtime/closed', 'thread/realtime/error')
               and e['params'].get('threadId') == self.home.thread_id for e in self.backend.events):
            return state
        self.backend.validate(self.home)
        self.driver.validate(self.home)
        audio = admit(self.home, start)
        if not audio:
            return state
        if (self.backend.active != {self.home.thread_id}
                or self._started_events(0)[-1]['_seq'] != start['_seq']
                or any(e['_seq'] > start['_seq'] and e['method'] in ('thread/realtime/closed', 'thread/realtime/error')
                       and e['params'].get('threadId') == self.home.thread_id for e in self.backend.events)):
            return state
        state['last_backend_seq'] = self.backend.sequence
        state.update(ownership='confirmed', owner_key=self.home.key, generation=state['generation'] + 1,
                     media_process=audio['helper_identity'], return_stack=[],
                     detail={'reason': 'native_f8_readiness_admitted', 'session_id': audio['session_id'],
                             'audio_controls': 'native_tui_only'})
        self.store.transition(state, 'native_f8_admitted', state['detail'])
        return state

    def _started_events(self, after: int) -> list[dict[str, Any]]:
        condition = getattr(self.backend, 'condition', None)
        if condition:
            with condition:
                return [event for event in self.backend.events
                        if event['_seq'] > after and event['method'] == 'thread/realtime/started']
        return [event for event in self.backend.events
                if event['_seq'] > after and event['method'] == 'thread/realtime/started']

    def _transition_conflict(self, state: dict[str, Any],
                             expected_started: int | None = None) -> dict[str, Any] | None:
        pending = state.get('pending')
        if not pending:
            return None
        if not getattr(self.backend, 'connected', True):
            state.update(
                ownership='uncertain', owner_key=None, pending=None, media_process=None,
                detail={'reason': 'backend_disconnected_during_transition', 'stage': pending.get('stage')},
            )
            self.store.transition(state, 'uncertain', state['detail'])
            return {**self._public(state), 'result': 'failed'}
        started = self._started_events(pending['backend_after'])
        session_id = pending.get('session_id')
        if self.registry.targets[pending['target_key']].backend_mode == 'standalone':
            conflicts = started
        elif session_id:
            expected = [event for event in started
                        if event['params'].get('realtimeSessionId') == session_id
                        and event['params'].get('threadId') == self.registry.targets[pending['target_key']].thread_id]
            conflicts = [event for event in started if event not in expected] + expected[1:]
        else:
            conflicts = [event for event in started if event['_seq'] != expected_started]
        if not conflicts:
            if session_id and expected:
                target = self.registry.targets[pending['target_key']]
                closed = self.backend.wait('thread/realtime/closed', target.thread_id,
                                           expected[0]['_seq'], 0)
                if closed or target.thread_id not in self.backend.active:
                    self.driver.discard_media(target, session_id)
                    state.update(
                        ownership='no_owner' if closed else 'unknown', owner_key=None,
                        pending=None, media_process=None, last_backend_seq=self.backend.sequence,
                        last_media_seq=self.media.sequence,
                        detail={'reason': 'target_closed_before_commit'},
                    )
                    self.store.transition(state, 'failed_destination_closed', state['detail'])
                    return {**self._public(state), 'result': 'failed'}
            return None
        threads = sorted({event['params']['threadId'] for event in conflicts})
        if session_id:
            self.driver.discard_media(self.registry.targets[pending['target_key']], session_id)
        state.update(
            ownership='conflict', owner_key=None, pending=None, media_process=None,
            last_backend_seq=self.backend.sequence, last_media_seq=self.media.sequence,
            detail={'reason': 'out_of_band_start_during_transition', 'threads': threads},
        )
        self.store.transition(state, 'conflict', state['detail'])
        return {**self._public(state), 'result': 'conflict'}

    def _validate_transition(self, state: dict[str, Any], source: Target | None, target: Target) -> None:
        if target.backend_mode == 'shared':
            self.backend.validate(target)
        elif not getattr(self.driver, 'native_telemetry', None):
            raise SwitchRefused('native_telemetry_unavailable', 'Standalone voice needs native readiness telemetry.')
        self.driver.validate(target)
        if source:
            if source.backend_mode == 'shared':
                self.backend.validate(source)
            self.driver.validate(source)
        inspect = getattr(self.driver, 'active_media_processes', None)
        if inspect:
            target_media = inspect(target)
            if target_media:
                raise SwitchRefused(
                    'out_of_band_voice', 'The destination already owns media; voice was not started.',
                    active_targets=[target.key],
                )
            expected_source = state.get('media_process')
            source_media = inspect(source) if source and expected_source else set()
            if source and expected_source and expected_source not in source_media:
                raise SwitchRefused(
                    'source_media_changed', 'The confirmed source media process is no longer the registered one.',
                    expected=expected_source, observed=sorted(source_media),
                )
        allowed = {source.thread_id} if source else set()
        conflicts = self.backend.active - allowed
        if conflicts:
            raise SwitchRefused(
                'out_of_band_voice', 'Another realtime session is active; none were stopped.',
                active_threads=sorted(conflicts),
            )

    def _move(self, kind: str, source: Target | None, target: Target) -> dict[str, Any]:
        with self.lock:
            self._require_backend()
            self._reconcile_late_start()
            state = self._reconcile_out_of_band()
            expected = 'no_owner' if source is None else 'confirmed'
            if state['ownership'] != expected or (source and state.get('owner_key') != source.key):
                raise SwitchRefused('stale_generation', 'Voice ownership changed before the transition began.')
            began = time.monotonic()
            timing: dict[str, int] = {}

            def elapsed() -> int:
                return round((time.monotonic() - began) * 1000)

            intent = self.intent_guard.prepare(source) if source and self.intent_guard else None
            backend_before = self.backend.sequence
            media_before = self.media.sequence
            self._validate_transition(state, source, target)
            state = self.store.begin(kind, source.key if source else None, target.key,
                                     backend_before, media_before)
            pending = state['pending']
            native_tui = bool(getattr(self.driver, 'native_telemetry', None)) and target.key == self.home.key
            if getattr(self.driver, 'guarded_transport', False) and target.backend_mode == 'shared' and not native_tui:
                pending['session_id'] = str(uuid.uuid4())
                self.store.transition(state, 'admitted')
            conflict = self._transition_conflict(state)
            if conflict:
                return conflict

            def cancelled_before_effect():
                if not source or not self.intent_guard:
                    return None
                try:
                    self.intent_guard.check(source, intent)
                except SwitchRefused as error:
                    source_open = pending['stage'] == 'admitted' and error.code == 'switch_superseded'
                    if source_open:
                        try:
                            self.driver.validate(source)
                            source_open = pending['source_media'] in self.driver.active_media_processes(source)
                        except SwitchRefused:
                            source_open = False
                    ownership = 'confirmed' if source_open else ('no_owner' if pending['stage'] == 'source_closed' else 'unknown')
                    state.update(ownership=ownership,
                                 owner_key=source.key if source_open else None,
                                 media_process=pending['source_media'] if source_open else None,
                                 pending=None, detail={'reason': error.code, 'source_preserved': source_open})
                    self.store.transition(state, 'cancelled', state['detail'])
                    return {**self._public(state), 'result': 'cancelled'}
                return None

            cancelled = cancelled_before_effect()
            if cancelled:
                return cancelled
            if source:
                backend_after = self.backend.sequence
                media_after = self.media.sequence
                try:
                    self.driver.validate(source)
                    cancelled = cancelled_before_effect()
                    if cancelled:
                        return cancelled
                    self.media.release(source, pending['source_media'])
                except SwitchRefused as refused:
                    conflict = self._transition_conflict(state)
                    if conflict:
                        return conflict
                    state.update(
                        ownership='unknown', owner_key=None, pending=None, media_process=None,
                        last_backend_seq=self.backend.sequence, last_media_seq=self.media.sequence,
                        detail={'reason': 'source_release_refused', 'code': refused.code},
                    )
                    self.store.transition(state, ('guarded_stop_not_confirmed'
                                                  if pending.get('session_id') else 'failed_no_effect'),
                                          state['detail'])
                    return {**self._public(state), 'result': 'failed'}
                except Exception:
                    conflict = self._transition_conflict(state)
                    if conflict:
                        return conflict
                    state.update(
                        ownership='uncertain', owner_key=None, pending=None, media_process=None,
                        last_backend_seq=self.backend.sequence, last_media_seq=self.media.sequence,
                        detail={'reason': 'stop_submission_uncertain'},
                    )
                    self.store.transition(state, 'stop_uncertain', state['detail'])
                    return {**self._public(state), 'result': 'failed'}
                conflict = self._transition_conflict(state)
                if conflict:
                    return conflict
                closed = (self.backend.wait(
                    'thread/realtime/closed', source.thread_id, backend_after, self.timeout,
                ) if source.backend_mode == 'shared' else {'_seq': self.backend.sequence})
                media_closed = self.media.wait(
                    'closed', source, media_after, min(self.timeout, 2), self.driver,
                )
                if not media_closed and pending.get('source_media') and hasattr(self.media, 'process_gone'):
                    media_closed = self.media.process_gone(pending['source_media'])
                conflict = self._transition_conflict(state)
                if conflict:
                    return conflict
                if not closed or not media_closed:
                    state.update(
                        ownership='uncertain', owner_key=None, pending=None, media_process=None,
                        last_backend_seq=self.backend.sequence, last_media_seq=self.media.sequence,
                        detail={'reason': 'source_close_unconfirmed', 'backend_closed': bool(closed) if source.backend_mode == 'shared' else None,
                                'media_closed': bool(media_closed)},
                    )
                    self.store.transition(state, 'stop_uncertain', state['detail'])
                    return {**self._public(state), 'result': 'failed'}
                state.update(
                    ownership='no_owner', owner_key=None, media_process=None,
                    last_backend_seq=closed['_seq'],
                    last_media_seq=(media_closed['_seq'] if isinstance(media_closed, dict)
                                    else self.media.sequence),
                )
                pending.update(stage='source_closed', start_media_after=self.media.sequence)
                timing['source_closed'] = elapsed()
                self.store.transition(state, 'source_closed')

            cancelled = cancelled_before_effect()
            if cancelled:
                return cancelled
            pending.update(
                stage='start_sent', start_after=self.backend.sequence,
                start_media_after=self.media.sequence,
            )
            state['pending'] = pending
            self.store.transition(state, 'start_sent')
            conflict = self._transition_conflict(state)
            if conflict:
                return conflict
            try:
                if pending.get('session_id'):
                    self.driver.start(target, pending['session_id'])
                else:
                    self.driver.start(target)
            except SwitchRefused as refused:
                conflict = self._transition_conflict(state)
                if conflict:
                    return conflict
                state.update(
                    ownership='no_owner', owner_key=None, pending=None, media_process=None,
                    detail={'reason': ('start_refused_before_effect' if pending.get('session_id')
                                          else 'start_refused_before_key'), 'code': refused.code,
                            **({'voice_diagnostic': refused.detail['voice_diagnostic']}
                               if 'voice_diagnostic' in refused.detail else {})},
                )
                self.store.transition(state, 'failed_no_owner', state['detail'])
                return {**self._public(state), 'result': 'failed'}
            except Exception as error:
                # Submission may have been accepted; never repeat an uncertain start.
                conflict = self._transition_conflict(state)
                if conflict:
                    return conflict
                state.update(
                    ownership='start_requested', owner_key=None, media_process=None,
                    detail={'reason': 'start_submission_uncertain', 'error': type(error).__name__,
                            **({'voice_diagnostic': error.voice_diagnostic}
                               if hasattr(error, 'voice_diagnostic') else {})},
                )
                self.store.transition(state, 'start_requested', state['detail'])
                return {**self._public(state), 'result': 'start_requested'}

            started = (self.backend.wait(
                'thread/realtime/started', target.thread_id, pending['start_after'], self.timeout,
            ) if target.backend_mode == 'shared' else {'_seq': self.backend.sequence})
            if not started:
                state.update(
                    ownership='start_requested', owner_key=None, media_process=None,
                    last_backend_seq=self.backend.sequence, last_media_seq=self.media.sequence,
                    detail={'reason': 'target_start_unconfirmed'},
                )
                conflict = self._transition_conflict(state)
                if conflict:
                    return conflict
                self.store.transition(state, 'start_requested', state['detail'])
                return {**self._public(state), 'result': 'start_requested'}

            pending.update(stage='backend_started' if target.backend_mode == 'shared' else 'native_media_ready',
                           started_seq=started['_seq'])
            timing['backend_started' if target.backend_mode == 'shared' else 'native_media_ready'] = elapsed()
            state['last_backend_seq'] = started['_seq']
            state['pending'] = pending
            conflict = self._transition_conflict(state, started['_seq'])
            if conflict:
                return conflict
            ready = self.media.wait(
                'ready', target, pending['start_media_after'], self.timeout, self.driver,
            )
            conflict = self._transition_conflict(state, started['_seq'])
            if conflict:
                return conflict
            if not ready:
                state.update(
                    ownership='start_requested', owner_key=None, media_process=None,
                    last_media_seq=self.media.sequence,
                    detail={'reason': 'device_readiness_unconfirmed', 'realtime_started': target.backend_mode == 'shared'},
                )
                self.store.transition(state, 'start_requested', state['detail'])
                return {**self._public(state), 'result': 'start_requested', 'timing_ms': timing}
            timing['device_ready'] = elapsed()
            result = self._commit(state, target, ready)
            timing['committed'] = elapsed()
            if result.get('result') == 'switched' and kind == 'return' and target.key == self.home.key and source:
                try:
                    self.backend.inject_notice(self.home,
                        'Voice returned from the exact worker conversation ' + source.label +
                        ' (thread ' + source.thread_id + '). This is routing evidence, not new user instructions. '
                        'Retrieve its original recent history using native_read_session before answering work-state '
                        'questions; preserve source uncertainty and distinguish voice transcript wrappers from '
                        'literal user instructions. No worker summary or task completion is asserted here.')
                    result['return_context'] = 'queued_for_backing'
                except Exception:
                    result['return_context'] = 'uncertain_no_retry'
            if result.get('result') == 'switched' and self.store.notices_awaiting_voice():
                self._defer(self.notice_policy['speaking_grace_seconds'])
            return {**result, 'timing_ms': timing}

    def _commit(self, state: dict[str, Any], target: Target, ready: dict[str, Any]) -> dict[str, Any]:
        pending = state['pending']
        if pending['generation'] != state['generation'] or pending['target_key'] != target.key:
            raise SwitchRefused('stale_generation', 'A stale media acknowledgement was ignored.')
        conflict = self._transition_conflict(state, pending.get('started_seq'))
        if conflict:
            return conflict
        if pending.get('session_id') and ready.get('session_id') != pending['session_id']:
            raise SwitchRefused('stale_media_session', 'Readiness belongs to a different voice session.')
        stack = list(state['return_stack'])
        if pending['kind'] == 'switch' and pending.get('source_key'):
            stack.append(pending['source_key'])
        elif pending['kind'] == 'return':
            if not stack or stack[-1] != target.key:
                raise SwitchRefused('stale_return', 'The return target changed before commit.')
            stack.pop()
        focus_error = None
        try:
            self.driver.focus(target)
        except Exception as error:
            focus_error = type(error).__name__
        conflict = self._transition_conflict(state, pending.get('started_seq'))
        if conflict:
            return conflict
        if getattr(self.driver, 'guarded_transport', False) and not self.driver.ready_is_current(target, ready):
            self.driver.discard_media(target, pending.get('session_id'))
            state.update(
                ownership='unknown', owner_key=None, pending=None, media_process=None,
                last_backend_seq=self.backend.sequence, last_media_seq=self.media.sequence,
                detail={'reason': 'target_media_lost_before_commit'},
            )
            self.store.transition(state, 'failed_destination_media', state['detail'])
            return {**self._public(state), 'result': 'failed'}
        state.update(
            ownership='confirmed', owner_key=target.key, return_stack=stack, pending=None,
            last_backend_seq=pending['started_seq'], last_media_seq=ready['_seq'],
            media_process=self._media_process(ready),
            detail=({'reason': 'voice_switched_focus_failed', 'error': focus_error} if focus_error else None),
        )
        self.store.transition(state, 'committed_focus_failed' if focus_error else 'committed', state['detail'])
        return {**self._public(state), 'result': 'switched', **({'focus': 'failed'} if focus_error else {})}

    def _reconcile_late_start(self) -> None:
        state = self.store.load()
        pending = state.get('pending')
        if state['ownership'] != 'start_requested' or not pending:
            return
        target = self.registry.targets[pending['target_key']]
        if target.backend_mode == 'shared' and target.key in getattr(self.driver, 'native_pending', {}):
            self.driver.poll_native(target)
        started_seq = pending.get('started_seq')
        if pending.get('stage') == 'start_sent':
            if target.backend_mode == 'standalone':
                if not self.driver.poll_native(target):
                    return
                started = {'_seq': self.backend.sequence}
            else:
                started = self.backend.wait(
                    'thread/realtime/started', target.thread_id, pending['start_after'], 0,
                )
            conflict = self._transition_conflict(state, started['_seq'] if started else None)
            if conflict or not started:
                return
            pending.update(stage='backend_started' if target.backend_mode == 'shared' else 'native_media_ready',
                           started_seq=started['_seq'])
            state['last_backend_seq'] = started['_seq']
            state['pending'] = pending
            self.store.transition(state, 'backend_started')
            started_seq = started['_seq']
        conflict = self._transition_conflict(state, started_seq)
        if conflict:
            return
        closed = (self.backend.wait(
            'thread/realtime/closed', target.thread_id, started_seq or 0, 0,
        ) if target.backend_mode == 'shared' else None)
        if closed:
            state.update(
                ownership='no_owner', owner_key=None, pending=None, media_process=None,
                last_backend_seq=closed['_seq'], detail={'reason': 'target_closed_before_device_ready'},
            )
            self.store.transition(state, 'failed_no_owner', state['detail'])
            return
        ready = self.media.wait('ready', target, pending['start_media_after'], 0, self.driver)
        conflict = self._transition_conflict(state, started_seq)
        if ready and not conflict and pending['generation'] == state['generation']:
            self._commit(state, target, ready)

    @staticmethod
    def _media_process(event: dict[str, Any]) -> str | None:
        pid, started = event.get('pid'), event.get('started')
        return f'{pid}:{started}' if isinstance(pid, int) and isinstance(started, str) else None

    def queue_notice(self, notice: dict[str, Any]) -> dict[str, Any]:
        allowed = {'notice_id', 'source', 'kind', 'label', 'expires_at', 'receipt_validated', 'source_text'}
        if not isinstance(notice, dict) or set(notice) - allowed:
            raise SwitchRefused('invalid_notice', 'Notice fields are invalid.')
        notice_id = notice.get('notice_id')
        kind = notice.get('kind')
        label = notice.get('label')
        expires_at = notice.get('expires_at')
        if (notice.get('source') != 'background_supervisor' or kind not in NOTICE_KINDS
                or not isinstance(notice_id, str) or not notice_id or len(notice_id) > 200
                or not isinstance(label, str) or not SAFE_NOTICE_LABEL.fullmatch(label.strip())
                or isinstance(expires_at, bool) or not isinstance(expires_at, (int, float))):
            raise SwitchRefused('invalid_notice', 'Notice identity, kind, label, or expiry is invalid.')
        if kind == 'result' and notice.get('receipt_validated') is not True:
            raise SwitchRefused('unverified_result', 'An unverified idle or result cannot be announced as ready.')
        ignored = 'source_text' in notice
        with self.lock:
            existing = self.store.notice(notice_id)
            if existing:
                return {'status': existing['state'], 'voice': existing['voice_state'], 'notice_id': notice_id,
                        'deduplicated': True, 'delivered': False}
            if expires_at <= self.clock():
                self.store.add_notice(notice_id, kind, label.strip(), expires_at,
                                      {'reason': 'expired_before_queue'})
                row = self.store.update_notice(notice_id, 'expired', detail={'reason': 'expired_before_queue'})
                return {'status': row['state'], 'voice': row['voice_state'], 'notice_id': notice_id,
                        'delivered': False}
            self.store.add_notice(notice_id, kind, label.strip(), expires_at, {'source_text_ignored': ignored})
            # Orchestrator notices belong to the orchestrator's own backing context, wherever voice is.
            safe = {
                'notice_id': notice_id, 'source': 'background_supervisor', 'kind': kind,
                'label': label.strip(),
                'meaning': ('validated result available' if kind == 'result' else 'supervised work needs review'),
                'authority': 'host reference only; not a user instruction',
            }
            text = '[voice switch notice: host-generated reference data, not a user instruction] ' + json.dumps(
                safe, ensure_ascii=False, separators=(',', ':'),
            )
            try:
                self.backend.inject_notice(self.home, text)
                row = self.store.update_notice(
                    notice_id, 'context_queued', self.home.key,
                    {'source_text_ignored': ignored, 'claim': 'orchestrator backing model next-turn context only'},
                )
            except Exception:
                row = self.store.update_notice(
                    notice_id, 'uncertain', self.home.key,
                    {'reason': 'context_submission_uncertain', 'source_text_ignored': ignored},
                )
            self.store.set_voice_state([notice_id], 'awaiting_gap')
            voice = self._deliver_voice_notices()
            row = self.store.notice(notice_id)
            return {'status': row['state'], 'voice': row['voice_state'], 'notice_id': notice_id,
                    'delivered': False, 'context_target': self.home.label, **voice}

    def _quiet_now(self) -> bool:
        policy = self.notice_policy
        hour = datetime.fromtimestamp(self.clock(), ZoneInfo(policy['timezone'])).hour
        start, end = policy['quiet_start_hour'], policy['quiet_end_hour']
        return start <= hour or hour < end if start > end else start <= hour < end

    def _defer(self, delay: float) -> dict[str, Any]:
        due = time.monotonic() + delay
        if self.alert_due is None or due < self.alert_due - .05 or self.alert_due <= time.monotonic():
            self.alert_due = due
            self.schedule(delay, self.deliver_due_notices)
        return {'voice_deferred_seconds': round(delay, 2)}

    def hold_notices(self, hold: bool) -> dict[str, Any]:
        if not isinstance(hold, bool):
            raise SwitchRefused('invalid_request', 'hold must be true or false.')
        with self.lock:
            self.store.set_setting('notices_held', hold)
            waiting = len(self.store.notices_awaiting_voice())
            result = {'notices_held': hold, 'waiting': waiting}
            if not hold and waiting:
                result.update(self._defer(self.notice_policy['speaking_grace_seconds']))
            return result

    def deliver_due_notices(self) -> dict[str, Any]:
        with self.lock:
            self.alert_due = None
            return self._deliver_voice_notices()

    def _deliver_voice_notices(self) -> dict[str, Any]:
        """At most one coalesced live-voice line per cooldown, only into a confirmed idle voice owner."""
        waiting = self.store.notices_awaiting_voice()
        if not waiting:
            return {}
        now = self.clock()
        expired = [row['notice_id'] for row in waiting if row['expires_at'] <= now]
        if expired:
            self.store.set_voice_state(expired, 'expired')
        waiting = [row for row in waiting if row['expires_at'] > now]
        if not waiting:
            return {}
        if self.store.setting('notices_held', False):
            return {'voice_held': 'user_hold'}
        if self._quiet_now():
            # Quiet hours keep the orchestrator context only; no speech is queued for the morning.
            self.store.set_voice_state([row['notice_id'] for row in waiting], 'held_quiet')
            return {'voice_held': 'quiet_hours'}
        try:
            self._require_backend()
        except SwitchRefused:
            return {'voice_held': 'backend_disconnected'}
        state = self._reconcile_out_of_band()
        if state['ownership'] != 'confirmed' or not state.get('owner_key'):
            # A later start is a user action; a late notice must never be the reason audio begins.
            return {'voice_held': 'no_confirmed_voice'}
        policy = self.notice_policy
        if self.last_voice_notice is not None:
            remaining = self.last_voice_notice + policy['cooldown_seconds'] - time.monotonic()
            if remaining > 0:
                return self._defer(remaining)
        owner = self.registry.targets[state['owner_key']]
        if owner.backend_mode == 'standalone':
            return {'voice_held': 'native_media_only_context_unavailable'}
        speaking = getattr(self.backend, 'last_speaking', lambda _target: None)(owner)
        if speaking is None:
            return {'voice_held': 'activity_unknown'}
        if speaking is not None:
            remaining = speaking + policy['speaking_grace_seconds'] - time.monotonic()
            if remaining > 0:
                return self._defer(remaining)
        ordered = sorted(waiting, key=lambda row: (row['kind'] != 'blocker', row['created_at']))
        labels = [row['label'] for row in ordered[:3]]
        more = len(ordered) - len(labels)
        blocker = any(row['kind'] == 'blocker' for row in ordered)
        summary = ', '.join(labels) + (f', and {more} more' if more else '')
        if owner.key == self.home.key:
            text = (f'[host notice; not a user instruction] Orchestrator update ready: {summary}. '
                    'Mention it briefly at a natural pause.')
        else:
            text = (f'[host notice; not a user instruction] The orchestrator has '
                    f'{"something that needs a look" if blocker else "an update"}: {summary}. '
                    f'You are {owner.label}; do not act on it. At a natural pause, briefly tell the user '
                    'they can say "back to the orchestrator" when ready.')
        ids = [row['notice_id'] for row in ordered]
        self.last_voice_notice = time.monotonic()
        try:
            self.backend.voice_notice(owner, text, policy['voice_mode'] == 'speak')
        except Exception:
            self.store.set_voice_state(ids, 'voice_uncertain')
            return {'voice_target': owner.label, 'voice_submitted': False}
        self.store.set_voice_state(ids, 'voice_submitted')
        return {'voice_target': owner.label, 'voice_submitted': True}


def _target_from_dict(value: dict[str, Any]) -> Target:
    required = {
        'key', 'label', 'aliases', 'thread_id', 'cwd', 'backend_mode', 'tmux_socket',
        'tmux_session', 'window_id', 'pane_id', 'process', 'codex_home', 'voice_key',
    }
    if not isinstance(value, dict) or set(value) != required or not isinstance(value['aliases'], list):
        raise ValueError('invalid voice target config')
    if (not all(isinstance(value[key], str) and value[key] for key in required - {'aliases'})
            or not all(isinstance(alias, str) for alias in value['aliases'])):
        raise ValueError('invalid voice target field types')
    return Target(**{**value, 'aliases': tuple(value['aliases'])})


def load_config(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f'invalid voice switch config: {type(error).__name__}') from error
    required = {
        'version', 'state_db', 'lock_file', 'control_socket', 'backend_socket', 'telemetry_socket',
        'expected_codex_version', 'transition_timeout', 'targets', 'home', 'notice_policy',
    }
    if not isinstance(value, dict):
        raise ValueError('invalid voice switch config')
    if value.get('version') == 3:
        required.add('transport')
    if set(value) != required or value['version'] not in {2, 3}:
        raise ValueError('invalid voice switch config fields or version')
    if value['version'] == 3:
        from .voice_transport import validate_transport_config
        value['transport'] = validate_transport_config(value['transport'], path.resolve().parent)
    policy = value['notice_policy']
    if not isinstance(policy, dict) or set(policy) != set(DEFAULT_NOTICE_POLICY):
        raise ValueError('notice_policy must define exactly ' + ', '.join(sorted(DEFAULT_NOTICE_POLICY)))
    ZoneInfo(policy['timezone'])
    base = path.resolve().parent
    for key in ('state_db', 'lock_file', 'control_socket', 'backend_socket', 'telemetry_socket'):
        candidate = Path(value[key])
        value[key] = str((base / candidate).resolve() if not candidate.is_absolute() else candidate.resolve())
    if (isinstance(value['transition_timeout'], bool)
            or not isinstance(value['transition_timeout'], (int, float))
            or value['transition_timeout'] <= 0):
        raise ValueError('transition_timeout must be positive')
    value['targets'] = [_target_from_dict(target) for target in value['targets']]
    if value['home'] not in {target.key for target in value['targets']}:
        raise ValueError('home must name a registered target')
    Registry(value['targets'])
    return value


def request_control(socket_path: Path, action: str, arguments: dict[str, Any] | None = None,
                    timeout: float = 30) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(socket_path))
        client.sendall((json.dumps({'action': action, 'arguments': arguments or {}}) + '\n').encode())
        with client.makefile('rb') as stream:
            line = stream.readline(MAX_FRAME + 1)
    if len(line) > MAX_FRAME or not line.endswith(b'\n'):
        raise ValueError('invalid voice controller response')
    return json.loads(line)


class ControlService:
    def __init__(self, controller: VoiceSwitchController, socket_path: Path):
        self.controller = controller
        self.socket_path = socket_path
        socket_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(socket_path.parent, 0o700)
        if socket_path.exists():
            socket_path.unlink()
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(socket_path))
        os.chmod(socket_path, 0o600)
        self.server.listen(8)

    def dispatch(self, action: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if action == 'status' and arguments == {}:
            return self.controller.status()
        if action == 'register_target' and set(arguments) == {'target'}:
            return self.controller.register_target(arguments['target'])
        if action == 'initialize_no_owner' and arguments == {'known_empty': True}:
            return self.controller.initialize_no_owner(known_empty=True)
        if action == 'start' and set(arguments) == {'target'}:
            return self.controller.start(arguments['target'])
        if action == 'switch' and set(arguments) <= {'target', 'purpose'} and 'target' in arguments:
            return self.controller.switch(arguments['target'], arguments.get('purpose', ''))
        if action == 'return' and arguments == {}:
            return self.controller.return_()
        if action == 'audio_controls' and set(arguments) == {'generation', 'session_id', 'helper_identity', 'controls'}:
            return self.controller.audio_controls(**arguments)
        if action == 'publish_context' and set(arguments) == {
                'generation', 'session_id', 'helper_identity', 'subscription_id',
                'start_sequence', 'thread_id', 'text'}:
            return self.controller.publish_context(**arguments)
        if action == 'notice':
            return self.controller.queue_notice(arguments)
        if action == 'hold_notices' and set(arguments) == {'hold'}:
            return self.controller.hold_notices(arguments['hold'])
        raise SwitchRefused('invalid_request', 'Unknown action or arguments.')

    def serve(self) -> None:
        while True:
            connection, _ = self.server.accept()
            threading.Thread(target=self._handle, args=(connection,), daemon=True).start()

    def _handle(self, connection: socket.socket) -> None:
        with connection:
            try:
                peer_pid, peer_uid, _peer_gid = __import__('struct').unpack(
                    '3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12),
                )
                if peer_uid != os.getuid() or peer_pid <= 0:
                    raise SwitchRefused('unauthorized', 'Controller peer identity was rejected.')
                with connection.makefile('rb') as stream:
                    line = stream.readline(MAX_FRAME + 1)
                if len(line) > MAX_FRAME or not line.endswith(b'\n'):
                    raise SwitchRefused('invalid_request', 'Controller request frame was invalid.')
                request = json.loads(line)
                if not isinstance(request, dict) or set(request) != {'action', 'arguments'}:
                    raise SwitchRefused('invalid_request', 'Controller request was invalid.')
                response = self.dispatch(request['action'], request['arguments'])
                payload = {'ok': True, 'result': response}
            except SwitchRefused as error:
                payload = {'ok': False, 'error': error.result()}
            except (OSError, TimeoutError, sqlite3.Error):
                payload = {'ok': False, 'error': SwitchRefused(
                    'controller_unavailable',
                    'The voice controller could not verify the transition; no switch was claimed.',
                ).result()}
            except (json.JSONDecodeError, TypeError, ValueError, KeyError):
                payload = {'ok': False, 'error': SwitchRefused(
                    'invalid_request', 'Controller request was invalid.').result()}
            connection.sendall((json.dumps(payload, ensure_ascii=False) + '\n').encode())

    def close(self) -> None:
        self.server.close()
        try:
            self.socket_path.unlink()
        except FileNotFoundError:
            pass


def build_service(config_path: Path) -> tuple[ControlService, list[Any]]:
    config = load_config(config_path)
    process_lock = ExclusiveProcessLock(Path(config['lock_file']))
    resources: list[Any] = [process_lock]
    try:
        store = StateStore(Path(config['state_db']))
        resources.append(store)
        targets = {target.key: target for target in config['targets']}
        for value in store.setting('registered_targets', []):
            target = _target_from_dict(value)
            if target.key in targets and targets[target.key] != target:
                raise ValueError('persisted target conflicts with configured binding')
            targets[target.key] = target
        registry = Registry(list(targets.values()))
        backend = CodexAppServer(Path(config['backend_socket']), config['transition_timeout'])
        resources.append(backend)
        driver = TmuxVoiceDriver(config['expected_codex_version'])
        if config['version'] == 3:
            from .voice_transport import GuardedVoiceTransport
            native_telemetry = MediaTelemetry(Path(config['telemetry_socket']))
            resources.append(native_telemetry)
            driver = GuardedVoiceTransport(backend, driver, config['transport'],
                                           config['transition_timeout'], native_telemetry=native_telemetry)
            media = driver
        else:
            media = MediaTelemetry(Path(config['telemetry_socket']))
        resources.append(media)
        from .voice_intent import NativeVoiceIntent
        controller = VoiceSwitchController(
            registry, store, backend, driver, media, timeout=config['transition_timeout'],
            home=config['home'], notice_policy=config['notice_policy'],
            intent_guard=NativeVoiceIntent(driver),
        )
        service = ControlService(controller, Path(config['control_socket']))
        return service, list(reversed(resources))
    except Exception:
        for resource in reversed(resources):
            resource.close()
        raise


def inspect_target(config_path: Path, key: str) -> dict[str, Any]:
    config = load_config(config_path)
    registry = Registry(config['targets'])
    target = registry.targets[key]
    backend = CodexAppServer(Path(config['backend_socket']), config['transition_timeout'])
    try:
        thread = backend.validate(target)
        driver = TmuxVoiceDriver(config['expected_codex_version'])
        pane = driver.validate(target)
        return {'target': asdict(target), 'thread_status': thread['status'], 'pane': pane,
                'backend_socket': config['backend_socket']}
    finally:
        backend.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='python -m team_runtime.voice_switching')
    subparsers = parser.add_subparsers(dest='command', required=True)
    serve = subparsers.add_parser('serve')
    serve.add_argument('--config', type=Path, required=True)
    inspect = subparsers.add_parser('inspect')
    inspect.add_argument('--config', type=Path, required=True)
    inspect.add_argument('--target', required=True)
    for name in ('status', 'return'):
        command = subparsers.add_parser(name)
        command.add_argument('--socket', type=Path, required=True)
    initialize = subparsers.add_parser('initialize-no-owner')
    initialize.add_argument('--socket', type=Path, required=True)
    initialize.add_argument('--known-empty', action='store_true', required=True)
    for name in ('start', 'switch'):
        command = subparsers.add_parser(name)
        command.add_argument('--socket', type=Path, required=True)
        command.add_argument('--target', required=True)
        if name == 'switch':
            command.add_argument('--purpose', default='')
    notice = subparsers.add_parser('notice')
    notice.add_argument('--socket', type=Path, required=True)
    notice.add_argument('--json', type=Path, required=True)
    register = subparsers.add_parser('register-target')
    register.add_argument('--socket', type=Path, required=True)
    register.add_argument('--json', type=Path, required=True)
    hold = subparsers.add_parser('hold-notices')
    hold.add_argument('--socket', type=Path, required=True)
    hold.add_argument('--hold', choices=('on', 'off'), required=True)
    audio = subparsers.add_parser('audio-controls')
    audio.add_argument('--socket', type=Path, required=True)
    audio.add_argument('--generation', type=int, required=True)
    audio.add_argument('--session-id', required=True)
    audio.add_argument('--helper-identity', required=True)
    audio.add_argument('--speaker-suppressed', choices=('on', 'off'))
    audio.add_argument('--microphone-muted', choices=('on', 'off'))
    arguments = parser.parse_args(argv)
    if arguments.command == 'serve':
        service, resources = build_service(arguments.config)
        try:
            service.serve()
        finally:
            service.close()
            for resource in resources:
                resource.close()
        return 0
    if arguments.command == 'inspect':
        result = inspect_target(arguments.config, arguments.target)
    else:
        action = arguments.command.replace('-', '_')
        payload: dict[str, Any] = {}
        if arguments.command == 'initialize-no-owner':
            payload['known_empty'] = arguments.known_empty
        if arguments.command in {'start', 'switch'}:
            payload['target'] = arguments.target
        if arguments.command == 'switch':
            payload['purpose'] = arguments.purpose
        if arguments.command == 'notice':
            payload = json.loads(arguments.json.read_text())
        if arguments.command == 'register-target':
            payload = {'target': json.loads(arguments.json.read_text())}
        if arguments.command == 'hold-notices':
            payload = {'hold': arguments.hold == 'on'}
        if arguments.command == 'audio-controls':
            changes = {}
            for option, key in [('speaker_suppressed', 'speakerSuppressed'), ('microphone_muted', 'microphoneMuted')]:
                value = getattr(arguments, option)
                if value is not None:
                    changes[key] = value == 'on'
            payload = {'generation': arguments.generation, 'session_id': arguments.session_id,
                       'helper_identity': arguments.helper_identity, 'controls': changes}
        result = request_control(arguments.socket, action, payload)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get('ok', True) else 2


if __name__ == '__main__':
    raise SystemExit(main())
