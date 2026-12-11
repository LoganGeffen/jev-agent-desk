from __future__ import annotations

import json
import os
import socket
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterable

from .models import Provider
from .runtime import TeamRuntime
from .scheduler import TeamScheduler
from .sources import SourceCoverageError
from . import memory

MAX_REQUEST_BYTES = 1024 * 1024


class ReadSocket:
    def __init__(self, runtime: TeamRuntime, path: str | Path, scope: str, *, brain_path: str | Path | None = None,
                 brain_aliases: str | Path | None = None):
        self.runtime = runtime
        self.path = Path(path).resolve()
        self.scope = scope
        self.brain_path = Path(brain_path) if brain_path else None
        self.brain_aliases = brain_aliases
        self.conversation_view = None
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
        bound = False
        try:
            previous_umask = os.umask(0o177)
            try:
                listener.bind(str(self.path))
                bound = True
            finally:
                os.umask(previous_umask)
            os.chmod(self.path, 0o600)
            info = self.path.lstat()
            self._identity = (info.st_dev, info.st_ino)
            listener.listen()
            listener.settimeout(0.2)
        except BaseException:
            listener.close()
            if bound:
                self.path.unlink(missing_ok=True)
            raise
        self._listener = listener
        self._thread = threading.Thread(target=self._serve, name='team-read-socket', daemon=True)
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
                response = self._handle_connection(connection)
                try:
                    connection.sendall(json.dumps(response, ensure_ascii=False).encode() + b'\n')
                except OSError:
                    pass

    def _handle_connection(self, connection: socket.socket) -> dict[str, Any]:
        request = bytearray()
        try:
            while b'\n' not in request:
                block = connection.recv(min(65536, MAX_REQUEST_BYTES + 1 - len(request)))
                if not block:
                    raise ValueError
                request.extend(block)
                if len(request) > MAX_REQUEST_BYTES:
                    return {'error': 'request too large'}
            line, trailing = bytes(request).split(b'\n', 1)
            if trailing or not line:
                raise ValueError
            payload = json.loads(line)
            if not isinstance(payload, dict) or set(payload) - {'tool', 'scope', 'arguments'} or not {'tool', 'scope'} <= payload.keys():
                raise ValueError
            if payload['scope'] != self.scope:
                return {'error': 'scope denied'}
            arguments = payload.get('arguments', {})
            if payload['tool'] in memory.READ_SCHEMAS:
                return {'result': memory.read(self.runtime, self.scope, payload['tool'], arguments)}
            if payload['tool'] == 'loops_list':
                from .loops import list_loops
                if set(arguments) - {'status', 'limit'}:
                    raise ValueError
                status, limit = arguments.get('status', 'open'), arguments.get('limit', 100)
                if status not in ('open', 'done', 'dropped', 'snoozed', 'all') or type(limit) is not int or not 1 <= limit <= 100:
                    raise ValueError
                with self.runtime.lock:
                    rows = list_loops(self.runtime.connection, self.scope, status, limit=limit)
                return {'result': {'scope': self.scope, 'loops': rows}}
            if payload['tool'] in {'brain_search', 'brain_sessions'}:
                if self.brain_path is None or not self.brain_path.exists():
                    return {'error': 'brain unavailable'}
                from .brain import Brain
                brain = Brain(self.brain_path, self.brain_aliases, read_only=True)
                try:
                    if payload['tool'] == 'brain_search':
                        if set(arguments) - {'query', 'kinds', 'limit'} or 'query' not in arguments:
                            raise ValueError
                        query, kinds, limit = arguments['query'], arguments.get('kinds'), arguments.get('limit', 8)
                        if (not isinstance(query, str) or not 1 <= len(query) <= 500 or
                                kinds is not None and (not isinstance(kinds, list) or len(kinds) > 8 or
                                any(not isinstance(kind, str) for kind in kinds)) or
                                type(limit) is not int or not 1 <= limit <= 20):
                            raise ValueError
                        result = brain.search(query, self.scope, kinds, limit)
                    else:
                        if set(arguments) - {'active_within_hours'}:
                            raise ValueError
                        hours = arguments.get('active_within_hours', 24)
                        if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours <= 720:
                            raise ValueError
                        result = brain.sessions(hours)
                finally:
                    brain.close()
                return {'result': {'scope': self.scope, 'results': result}}
            if arguments != {}:
                raise ValueError
            if payload['tool'] == 'team_context':
                return {'result': self.runtime.context(self.scope) | ({'conversation_support': self.conversation_view()} if self.conversation_view else {})}
            if payload['tool'] == 'team_status':
                return {'result': self.runtime.status(self.scope)}
            return {'error': 'unknown tool'}
        except (TimeoutError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError, KeyError):
            return {'error': 'invalid request'}


class TeamMonitor:
    def __init__(
        self,
        runtime: TeamRuntime,
        sources: Iterable[Any],
        provider: Provider,
        *,
        scope: str,
        socket_path: str | Path,
        poll_seconds: float,
        role_seconds: float,
        max_workers: int = 2,
        supervisor: Any | None = None,
        assistant: Any | None = None,
        analysis: dict[str, Any] | None = None,
        brain: dict[str, Any] | None = None,
        self_emails: Iterable[str] = (),
    ):
        if not isinstance(scope, str) or not scope.strip():
            raise ValueError('scope must be a non-empty string')
        if poll_seconds <= 0 or role_seconds <= 0:
            raise ValueError('poll and role intervals must be positive')
        self.runtime = runtime
        self.sources = tuple(sources)
        self.scope = scope
        self.poll_seconds = poll_seconds
        self.role_seconds = role_seconds
        self.stop_event = threading.Event()
        source_ids = set()
        for source in self.sources:
            if source.scope != scope:
                raise ValueError(f'source {source.source_id!r} is outside configured scope')
            if not isinstance(source.source_id, str) or not source.source_id:
                raise ValueError('source_id must be a non-empty string')
            if source.source_id in source_ids:
                raise ValueError(f'duplicate source_id {source.source_id!r}')
            source_ids.add(source.source_id)
        self.sweep_mode = bool(analysis and analysis.get('mode') == 'sweep')
        self.brain_config = brain
        self.brain = None
        self.brain_pool = None
        self.brain_future = None
        if brain:
            from .brain import Brain
            writer = Brain(brain['path'], brain.get('aliases'))
            writer.close()
            self.brain = Brain(brain['path'], brain.get('aliases'), read_only=True)
            self.brain_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='team-brain')
        if self.sweep_mode:
            from .sweep import SweepScheduler
            self.scheduler = SweepScheduler(
                runtime, provider, scope=scope,
                interval_seconds=analysis['interval_seconds'],
                max_events=analysis['max_events'], max_bytes=analysis['max_bytes'],
                self_emails=self_emails,
                ledger=analysis.get('ledger', False),
                prompt_token_budget=analysis.get('prompt_token_budget', 25000),
                brain=self.brain,
            )
        else:
            self.scheduler = TeamScheduler(runtime, provider, max_workers=max_workers, event_limit=8)
        self.socket = ReadSocket(runtime, socket_path, scope,
                                 brain_path=brain.get('path') if brain else None,
                                 brain_aliases=brain.get('aliases') if brain else None)
        self.supervisor = supervisor
        self.assistant = assistant
        self.source_locks = {source.source_id: threading.RLock() for source in self.sources}
        if assistant and assistant.native_state:
            assistant.native_state.refresh = self._refresh_native
        self.socket.conversation_view = assistant.read_view if assistant else None

    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        try:
            if not self.sweep_mode:
                for role in ('awareness', 'task_coordination'):
                    self.runtime.ensure_responsibility(
                        f'monitor:{self.scope}:{role}', self.scope, role, self.role_seconds, 0
                    )
            self.socket.start()
            if self.assistant:
                self.assistant.start()
            if self.supervisor:
                self.supervisor.start()
            next_poll = 0.0
            next_supervision = 0.0
            next_assistant = 0.0
            next_brain = 0.0
            while not self.stop_event.is_set():
                self.scheduler.collect_completed()
                now = time.monotonic()
                if now >= next_poll:
                    self._poll_sources()
                    if self.assistant and not self.assistant.native_state:
                        self.assistant.tick()
                    next_poll = now + self.poll_seconds
                if self.assistant and self.assistant.native_state and time.monotonic() >= next_assistant:
                    self.assistant.tick()
                    next_assistant = time.monotonic() + 1
                if self.supervisor and now >= next_supervision:
                    self.supervisor.tick()
                    next_supervision = now + self.supervisor.poll_seconds
                if self.brain and now >= next_brain:
                    if self.brain_future is None or self.brain_future.done():
                        if self.brain_future:
                            try:
                                self.brain_future.result()
                            except Exception:
                                pass
                        self.brain_future = self.brain_pool.submit(self._index_brain)
                        next_brain = now + self.brain_config.get('interval_seconds', 300)
                self.scheduler.submit_due(time.time(), require_events=True)
                self.stop_event.wait(min(0.1, max(0.0, next_poll - time.monotonic())))
        finally:
            if self.assistant:
                self.assistant.stop()
            if self.supervisor:
                self.supervisor.stop()
            self.scheduler.close()
            self.socket.stop()
            for source in self.sources:
                close = getattr(source, 'close', None)
                if close:
                    close()
            if self.brain:
                self.brain_pool.shutdown(wait=True)
                self.brain.close()

    def _index_brain(self):
        from .brain import Brain
        brain = Brain(self.brain_config['path'], self.brain_config.get('aliases'))
        try:
            brain.index_monitor_db(self.runtime.path, self.scope)
            brain.index_loops(self.runtime.path, self.scope)
            brain.index_sessions(self.brain_config.get('session_roots', ()))
            if self.brain_config.get('memory_root'):
                brain.index_memory(self.brain_config['memory_root'])
            if self.brain_config.get('voice_record'):
                brain.index_voice(self.brain_config['voice_record'])
        finally:
            brain.close()

    def _refresh_native(self):
        source_id = self.assistant.native_state.config['source_id']
        self._poll_sources(only=source_id)
        status = next(row for row in self.runtime.source_statuses(self.scope) if row['source_id'] == source_id)
        if status['last_error']:
            raise SourceCoverageError('Original native user capture is unavailable')

    def _poll_sources(self, only=None) -> None:
        for source in self.sources:
            if only is not None and source.source_id != only:
                continue
            with self.source_locks[source.source_id]:
                self._poll_source(source)

    def _poll_source(self, source):
        try:
            previous_cursor = self.runtime.current_cursor(self.scope, source.source_id)
            batch = source.poll(previous_cursor)
            accepted = 0
            if batch is not None:
                if not isinstance(batch.cursor, str) or not batch.cursor:
                    raise ValueError('source cursor must be a non-empty string')
                from .connected_sources import NativeUserSource
                principal = source.principal if isinstance(source, NativeUserSource) else None
                accepted = self.runtime.accept_batch(
                    self.scope, source.source_id, previous_cursor, batch.cursor, batch.events,
                    _user_principal=principal,
                )
        except Exception as error:
            self.runtime.record_source_poll(
                self.scope, source.source_id, error=(str(error) if isinstance(error, SourceCoverageError)
                                                    else type(error).__name__)
            )
        else:
            self.runtime.record_source_poll(
                self.scope, source.source_id, accepted_events=accepted
            )
