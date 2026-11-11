from __future__ import annotations

import json
import os
from pathlib import Path
import select
import re
import struct
import subprocess
import tempfile
import threading
import time
from typing import Any

from .voice_switch_types import SwitchRefused, Target


class VoiceHelper:
    def __init__(self, command: list[str], timeout: float):
        self.timeout = timeout
        self.lock = threading.RLock()
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, bufsize=0)
        self.stderr_tail = bytearray()
        self.stderr_lock = threading.Lock()
        self.stderr_reader = threading.Thread(target=self._drain_stderr, daemon=True)
        self.stderr_reader.start()
        self.started = (Path('/proc') / str(self.process.pid) / 'stat').read_text().rsplit(')', 1)[1].split()[19]
        self.identity = f'{self.process.pid}:{self.started}'
        os.set_blocking(self.process.stdin.fileno(), False)
        os.set_blocking(self.process.stdout.fileno(), False)

    def _drain_stderr(self) -> None:
        try:
            while True:
                chunk = self.process.stderr.read(4096)
                if not chunk:
                    return
                with self.stderr_lock:
                    self.stderr_tail.extend(chunk)
                    del self.stderr_tail[:-8192]
        except (OSError, ValueError):
            return

    def failure_diagnostic(self, stage: str, error: Exception) -> dict[str, str]:
        safe = {'stage': stage, 'error_class': type(error).__name__}
        try:
            directory = Path(tempfile.mkdtemp(prefix='jev-voice-failure-'))
            path = directory / 'helper-stderr.json'
            with self.stderr_lock:
                tail = bytes(self.stderr_tail).decode('utf-8', errors='replace')
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as output:
                json.dump({**safe, 'stderr_tail': tail}, output)
            safe['private_diagnostic_path'] = str(path)
        except OSError:
            safe['diagnostic_capture'] = 'unavailable'
        return safe

    def _read(self, length: int, deadline: float) -> bytes:
        result = bytearray()
        fd = self.process.stdout.fileno()
        while len(result) < length:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                raise TimeoutError('voice helper response timed out')
            chunk = os.read(fd, length - len(result))
            if not chunk:
                raise EOFError('voice helper closed')
            result.extend(chunk)
        return bytes(result)

    def exchange(self, message: dict[str, Any], expected: str) -> dict[str, Any]:
        with self.lock:
            payload = json.dumps(message, separators=(',', ':')).encode()
            if len(payload) > 131072:
                raise ValueError('voice helper frame too large')
            frame = memoryview(struct.pack('>I', len(payload)) + payload)
            deadline = time.monotonic() + self.timeout
            fd = self.process.stdin.fileno()
            while frame:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                    raise TimeoutError('voice helper write timed out')
                frame = frame[os.write(fd, frame):]
            length, = struct.unpack('>I', self._read(4, deadline))
            if not 0 < length <= 131072:
                raise ValueError('invalid voice helper frame size')
            response = json.loads(self._read(length, deadline))
            if not isinstance(response, dict) or response.get('type') != expected:
                raise ValueError('unexpected voice helper response')
            return response

    def close(self) -> bool:
        with self.lock:
            clean = False
            try:
                if self.process.poll() is None:
                    self.exchange({'type': 'close'}, 'closed')
                    clean = self.process.wait(timeout=self.timeout) == 0
            except (OSError, ValueError, EOFError, TimeoutError, subprocess.TimeoutExpired):
                pass
            finally:
                if self.process.poll() is None:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=2)
                self.process.stdin.close()
                self.process.stdout.close()
                self.stderr_reader.join(timeout=1)
                self.process.stderr.close()
            return clean


class GuardedVoiceTransport:
    guarded_transport = True

    def __init__(self, backend: Any, panes: Any, config: dict[str, Any], timeout: float = 30, native_telemetry=None):
        self.native_telemetry = native_telemetry
        self.native_calls = {}
        self.native_pending = {}
        self.backend = backend
        self.panes = panes
        self.config = config
        self.timeout = timeout
        self.condition = threading.Condition()
        self.events: list[dict[str, Any]] = []
        self.calls: dict[str, dict[str, Any]] = {}
        self.stopped = threading.Event()
        self.poller = threading.Thread(target=self._poll, daemon=True)
        self.poller.start()

    @property
    def sequence(self) -> int:
        with self.condition:
            return len(self.events)

    def validate(self, target: Target) -> dict[str, Any]:
        return self.panes.validate(target)

    def focus(self, target: Target) -> None:
        self.panes.focus(target)

    def active_media_processes(self, target: Target) -> set[str]:
        native = self.panes.active_media_processes(target)
        with self.condition:
            call = self.calls.get(target.key)
            if call and call['helper'].process.poll() is None:
                return {*native, call['helper'].identity}
        return native

    def _emit(self, kind: str, call: dict[str, Any]) -> None:
        helper = call['helper']
        with self.condition:
            self.events.append({'event': kind, 'target': call['target'].key,
                                'session_id': call['session_id'], 'pid': helper.process.pid,
                                'started': helper.started, '_seq': len(self.events) + 1})
            self.condition.notify_all()

    def _owns(self, call: dict[str, Any]) -> bool:
        with self.condition:
            return self.calls.get(call['target'].key) is call

    def _close_media(self, call: dict[str, Any]) -> None:
        with self.condition:
            if self.calls.get(call['target'].key) is not call:
                return
            del self.calls[call['target'].key]
        call['helper'].close()
        self._emit('closed', call)

    def _check_starts(self, call: dict[str, Any]) -> dict[str, Any] | None:
        with self.backend.condition:
            starts = [e for e in self.backend.events if e['_seq'] > call['after']
                      and e['method'] == 'thread/realtime/started']
        if any(e['params'].get('threadId') != call['target'].thread_id
               or e['params'].get('realtimeSessionId') != call['session_id'] for e in starts):
            raise RuntimeError('voice ownership changed during media startup')
        if len(starts) > 1:
            raise RuntimeError('voice session started more than once')
        if starts:
            closed = self.backend.wait('thread/realtime/closed', call['target'].thread_id,
                                       starts[0]['_seq'], 0)
            if closed or call['target'].thread_id not in self.backend.active:
                raise RuntimeError('voice session closed during media startup')
        return starts[0] if starts else None

    def start(self, target: Target, session_id: str | None = None) -> None:
        if target.backend_mode == 'standalone' or session_id is None:
            if not self.native_telemetry:
                raise SwitchRefused('native_telemetry_unavailable', 'Native media readiness listener is unavailable.')
            self.panes.validate(target)
            if self.active_media_processes(target):
                raise SwitchRefused('destination_has_media', 'The destination already owns media.')
            after, began = self.native_telemetry.sequence, time.monotonic()
            backend_after = self.backend.sequence
            self.native_pending[target.key] = {'after': after, 'began': began, 'backend_after': backend_after}
            self.panes.start(target)
            start = ({'_at': began, 'params': {}} if target.backend_mode == 'standalone' else
                     self.backend.wait('thread/realtime/started', target.thread_id, backend_after, self.timeout))
            ready = self.native_telemetry.wait('ready', target, after, self.timeout, self.panes)
            if not start or not ready or not self.admit_native(target, start, after=after):
                raise RuntimeError('Native F8 readiness not confirmed; never retry automatically')
            self.native_pending.pop(target.key, None)
            return
        self.validate(target)
        if self.active_media_processes(target):
            raise SwitchRefused('destination_has_media', 'The destination already owns media.')
        try:
            helper = VoiceHelper([self.config['helper']], self.timeout)
        except OSError as error:
            raise SwitchRefused('media_start_refused', 'Voice media could not be launched.') from error
        call = {'target': target, 'helper': helper, 'session_id': session_id,
                'after': self.backend.sequence, 'ready': False,
                'controls': dict(self.config['controls']), 'controls_uncertain': False}
        with self.condition:
            self.calls[target.key] = call
        submitted = False
        stage = 'hello'
        try:
            helper.exchange({'type': 'hello', 'protocol': 1,
                             'buildCommit': self.config['build_commit']}, 'ready')
            stage = 'initializeRuntime'
            helper.exchange({'type': 'initializeRuntime'}, 'runtimeReady')
            stage = 'startTransport'
            offer = helper.exchange({'type': 'startTransport'}, 'offer')['sdp']
            if not isinstance(offer, str) or not 0 < len(offer) <= 65536:
                raise ValueError('invalid voice offer')
            self.validate(target)
            self._check_starts(call)
            submitted = True
            stage = 'backend_startIfIdle'
            response = self.backend.call('thread/realtime/startIfIdle', {
                'threadId': target.thread_id, 'realtimeSessionId': session_id,
                'startIfIdle': True, 'outputModality': 'audio', 'version': 'v3',
                'clientManagedHandoffs': False, 'includeStartupContext': True,
                'transport': {'type': 'webrtc', 'sdp': offer},
            }, timeout=self.timeout)
            if response.get('realtimeSessionId') != session_id:
                raise RuntimeError('guarded start did not acknowledge its session identity')
            stage = 'backend_started'
            started = self.backend.wait('thread/realtime/started', target.thread_id,
                                        call['after'], self.timeout)
            if not started or self._check_starts(call) != started:
                raise RuntimeError('guarded voice start was not confirmed')
            stage = 'backend_sdp'
            answer = self.backend.wait('thread/realtime/sdp', target.thread_id,
                                       started['_seq'], self.timeout)
            self._check_starts(call)
            if not answer:
                raise TimeoutError('voice answer was not observed')
            stage = 'applyAnswer'
            helper.exchange({'type': 'applyAnswer', 'sdp': answer['params']['sdp']}, 'transportReady')
            stage = 'openDevices'
            helper.exchange({'type': 'openDevices', 'selection': self.config['selection']}, 'devicesOpened')
            stage = 'startup_audio_controls'
            helper.exchange({'type': 'setAudioControls', 'controls': self.config['controls']},
                            'audioControlsApplied')
            self._check_starts(call)
            call['ready'] = True
            self._emit('ready', call)
        except Exception as error:
            self._close_media(call)
            diagnostic = helper.failure_diagnostic(stage, error)
            if isinstance(error, SwitchRefused):
                error.detail['voice_diagnostic'] = diagnostic
                raise
            if not submitted:
                raise SwitchRefused('media_start_refused', 'Voice media could not be prepared.',
                                    voice_diagnostic=diagnostic) from error
            error.voice_diagnostic = diagnostic
            raise

    def ready_is_current(self, target: Target, ready: dict[str, Any]) -> bool:
        with self.condition:
            native = self.native_calls.get(target.key)
            if native:
                return ((native['pid'], native['started']) == (ready.get('pid'), ready.get('started'))
                        and self.panes.active_media_processes(target) == {native['identity']})
        with self.condition:
            call = self.calls.get(target.key)
            return bool(call and call['target'] == target and call['ready']
                        and call['session_id'] == ready.get('session_id')
                        and call['helper'].process.pid == ready.get('pid')
                        and call['helper'].started == ready.get('started')
                        and call['helper'].process.poll() is None)

    def admit_native(self, target: Target, start: dict[str, Any], *, after=0) -> dict[str, Any] | None:
        if not self.native_telemetry or target.key in self.calls:
            return None
        ready = self.native_telemetry.wait('ready', target, after, 0, self.panes)
        while ready:
            newer = self.native_telemetry.wait('ready', target, ready['_seq'], 0, self.panes)
            if not newer:
                break
            ready = newer
        if not ready or ready.get('_at', 0) < start['_at']:
            return None
        identity = f"{ready['pid']}:{ready['started']}"
        if self.panes.active_media_processes(target) != {identity}:
            return None
        session = start['params'].get('realtimeSessionId')
        if not session and target.backend_mode != 'standalone':
            return None
        with self.condition:
            previous = self.native_calls.get(target.key)
            if previous and previous['identity'] == identity and (previous['session_id'] != session
                    or previous.get('start_seq') != start.get('_seq')):
                return None
            if not previous or previous['identity'] != identity:
                call = {'target': target, 'identity': identity, 'session_id': session,
                        'pid': ready['pid'], 'started': ready['started'], 'native_after': ready['_seq'],
                        'start_seq': start.get('_seq')}
                self.native_calls[target.key] = call
                self.events.append({'event': 'ready', 'target': target.key, 'session_id': session,
                                    'pid': ready['pid'], 'started': ready['started'], '_seq': len(self.events) + 1})
                self.condition.notify_all()
            return self.audio_controls_status(target)

    def poll_native(self, target):
        pending = self.native_pending.get(target.key)
        if not pending:
            return None
        start = ({'_at': pending['began'], 'params': {}} if target.backend_mode == 'standalone' else
                 self.backend.wait('thread/realtime/started', target.thread_id, pending['backend_after'], 0))
        if not start:
            return None
        audio = self.admit_native(target, start, after=pending['after'])
        if audio:
            self.native_pending.pop(target.key, None)
        return audio

    def _sync_native_closed(self):
        if not self.native_telemetry:
            return
        with self.condition:
            calls = list(self.native_calls.values())
        for call in calls:
            try:
                closed = self.native_telemetry.wait('closed', call['target'], call['native_after'], 0, self.panes)
            except (SwitchRefused, OSError):
                continue
            gone = getattr(self.native_telemetry, 'process_gone', lambda identity: False)(call['identity'])
            if gone or (closed and (closed['pid'], closed['started']) == (call['pid'], call['started'])):
                with self.condition:
                    if self.native_calls.get(call['target'].key) is call:
                        del self.native_calls[call['target'].key]
                        self.events.append({'event': 'closed', 'target': call['target'].key,
                                            'session_id': call['session_id'], 'pid': call['pid'],
                                            'started': call['started'], '_seq': len(self.events) + 1,
                                            'proof': 'process_exit' if gone else 'authenticated_closed'})
                        self.condition.notify_all()

    def audio_controls_status(self, target: Target) -> dict[str, Any] | None:
        with self.condition:
            native = self.native_calls.get(target.key)
            if native:
                if native['identity'] not in self.panes.active_media_processes(target):
                    return None
                return {'session_id': native['session_id'], 'helper_identity': native['identity'],
                        'controls': {}, 'controls_supported': False, 'uncertain': False,
                        'scope': 'native_tui_media_readiness_observed_controls_owned_by_tui'}
            call = self.calls.get(target.key)
            if not call or not call['ready']:
                return None
            return {'session_id': call['session_id'], 'helper_identity': call['helper'].identity,
                    'controls': dict(call['controls']), 'uncertain': call['controls_uncertain'],
                    'scope': 'host_gate_local_endpoint_controls_remain_independent'}

    def set_audio_controls(self, target: Target, session_id: str, identity: str,
                           changes: dict[str, bool]) -> dict[str, Any]:
        with self.condition:
            call = self.calls.get(target.key)
        if not call or call['session_id'] != session_id or call['helper'].identity != identity:
            raise SwitchRefused('stale_audio_control', 'Audio control belongs to a previous call.')
        with call['helper'].lock:
            if not self._owns(call) or not call['ready'] or call['helper'].process.poll() is not None:
                raise SwitchRefused('stale_audio_control', 'The media owner is no longer available.')
            self._check_starts(call)
            if call['controls_uncertain']:
                raise SwitchRefused('audio_control_uncertain', 'A previous control was not acknowledged; it will not be retried.')
            controls = {**call['controls'], **changes}
            call['controls_uncertain'] = True
            try:
                call['helper'].exchange({'type': 'setAudioControls', 'controls': controls},
                                        'audioControlsApplied')
            except (OSError, ValueError, EOFError, TimeoutError) as error:
                raise SwitchRefused('audio_control_uncertain', 'Audio control acknowledgement was lost; no retry was made.') from error
            call['controls'] = controls
            call['controls_uncertain'] = False
            return self.audio_controls_status(target)

    def discard_media(self, target: Target, session_id: str | None = None,
                      *, identity: str | None = None) -> None:
        with self.condition:
            call = self.calls.get(target.key)
        if call and (call['session_id'] == session_id or call['helper'].identity == identity):
            self._close_media(call)

    def release(self, target: Target, identity: str) -> None:
        with self.condition:
            native = self.native_calls.get(target.key)
        if native:
            self.panes.validate(target)
            if native['identity'] != identity or identity not in self.panes.active_media_processes(target):
                raise SwitchRefused('source_media_changed', 'The native media identity changed.')
            if target.backend_mode == 'standalone':
                self.panes.stop_native(target, identity)
                return
            if target.backend_mode == 'shared':
                result = self.backend.call('thread/realtime/stopIfSession', {
                    'threadId': target.thread_id, 'expectedRealtimeSessionId': native['session_id']}, timeout=self.timeout)
                if result.get('stopped') is not True:
                    raise SwitchRefused('source_session_changed', 'Native session no longer matches.')
            try:
                self.native_telemetry.release(target, identity)
            except SwitchRefused:
                if not getattr(self.native_telemetry, 'process_gone', lambda value: False)(identity):
                    raise
            return
        with self.condition:
            call = self.calls.get(target.key)
        if not call or call['helper'].identity != identity:
            raise SwitchRefused('source_media_changed', 'The confirmed media owner is no longer available.')
        try:
            response = self.backend.call('thread/realtime/stopIfSession', {
                'threadId': target.thread_id, 'expectedRealtimeSessionId': call['session_id'],
            }, timeout=self.timeout)
            if response.get('stopped') is not True:
                raise SwitchRefused('source_session_changed', 'The backend voice owner changed; it was not stopped.')
        finally:
            self._close_media(call)

    def wait(self, kind: str, target: Target, after: int, timeout: float,
             driver: Any) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        with self.condition:
            while True:
                event = next((e for e in self.events if e['_seq'] > after
                              and e['event'] == kind and e['target'] == target.key), None)
                if event:
                    return event
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.condition.wait(remaining)

    def _poll(self) -> None:
        while not self.stopped.wait(.2):
            self._sync_native_closed()
            with self.condition:
                calls = [c for c in self.calls.values() if c['ready']]
            for call in calls:
                try:
                    with call['helper'].lock:
                        if self._owns(call):
                            call['helper'].exchange({'type': 'inspectAudio'}, 'audioState')
                except (OSError, ValueError, EOFError, TimeoutError):
                    self._close_media(call)

    def close(self) -> None:
        self.stopped.set()
        with self.condition:
            calls = list(self.calls.values())
        for call in calls:
            try:
                self.release(call['target'], call['helper'].identity)
            except Exception:
                self._close_media(call)
        self.poller.join(timeout=self.timeout + 2)


def validate_transport_config(value: Any, base: Path) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {'helper', 'build_commit', 'selection', 'controls'}:
        raise ValueError('guarded transport requires helper, build_commit, selection and controls')
    if not isinstance(value['build_commit'], str) or not re.fullmatch(r'[0-9a-f]{40}', value['build_commit']):
        raise ValueError('guarded transport requires the exact native build commit')
    helper = Path(value['helper'])
    helper = (base / helper).resolve() if not helper.is_absolute() else helper.resolve()
    if not helper.is_file() or not os.access(helper, os.X_OK):
        raise ValueError('guarded transport helper must be an executable file')
    selection = value['selection']
    if not isinstance(selection, dict) or set(selection) != {'microphone', 'speaker', 'channel'}:
        raise ValueError('invalid guarded transport device selection')
    if any(selection[key] is not None and not isinstance(selection[key], str)
           for key in ('microphone', 'speaker')):
        raise ValueError('invalid guarded transport device name')
    channels = selection['channel']
    if channels is not None and (not isinstance(channels, list) or not channels
            or any(type(channel) is not int or not 1 <= channel <= 65535 for channel in channels)):
        raise ValueError('invalid guarded transport microphone channels')
    controls = value['controls']
    if (not isinstance(controls, dict) or set(controls) != {'microphoneMuted', 'speakerSuppressed'}
            or any(type(control) is not bool for control in controls.values())):
        raise ValueError('invalid guarded transport audio controls')
    return {**value, 'helper': str(helper)}
