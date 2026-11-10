from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from team_runtime.voice_switching import Registry, StateStore, SwitchRefused, VoiceSwitchController, load_config
from team_runtime.voice_transport import GuardedVoiceTransport, validate_transport_config
from test_voice_switching import FakeBackend, FakeDriver, FakeMedia, target


HELPER = '''#!/usr/bin/python3
import json, struct, sys
while True:
    header = sys.stdin.buffer.read(4)
    if not header: break
    length, = struct.unpack('>I', header)
    request = json.loads(sys.stdin.buffer.read(length))
    kind = request['type']
    response = {
        'hello': {'type': 'ready'},
        'initializeRuntime': {'type': 'runtimeReady'},
        'startTransport': {'type': 'offer', 'sdp': 'synthetic-offer'},
        'applyAnswer': {'type': 'transportReady'},
        'openDevices': {'type': 'devicesOpened'},
        'setAudioControls': {'type': 'audioControlsApplied'},
        'inspectAudio': {'type': 'audioState', 'state': {'microphonePeak': 0, 'speakerPeak': 0}},
        'close': {'type': 'closed'},
    }[kind]
    body = json.dumps(response).encode()
    sys.stdout.buffer.write(struct.pack('>I', len(body)) + body)
    sys.stdout.buffer.flush()
    if kind == 'close': break
'''


class GuardedBackend(FakeBackend):
    def __init__(self, targets):
        super().__init__(targets)
        self.owners = {}
        self.requests = []
        self.supported = True
        self.on_start = None
        self.start_timeout = False

    def event(self, method, thread, **params):
        with self.condition:
            event = {'method': method, 'params': {'threadId': thread, **params},
                     '_seq': len(self.events) + 1, '_at': time.monotonic()}
            self.events.append(event)
            if method == 'thread/realtime/started':
                self.active.add(thread)
            elif method == 'thread/realtime/closed':
                self.active.discard(thread)
            self.condition.notify_all()

    def call(self, method, params, timeout=None):
        self.requests.append((method, params))
        if not self.supported:
            raise SwitchRefused('backend_rejected', 'method not found')
        if method == 'thread/realtime/startIfIdle':
            thread = params['threadId']
            if thread in self.owners:
                raise SwitchRefused('backend_rejected', 'voice occupied')
            session = params['realtimeSessionId']
            self.owners[thread] = session
            self.event('thread/realtime/started', thread, realtimeSessionId=session)
            self.event('thread/realtime/sdp', thread, sdp='synthetic-answer')
            if self.on_start:
                self.on_start(self, thread)
            if self.start_timeout:
                raise TimeoutError('response lost')
            return {'realtimeSessionId': session}
        if method == 'thread/realtime/stopIfSession':
            thread = params['threadId']
            if self.owners.get(thread) != params['expectedRealtimeSessionId']:
                return {'stopped': False}
            del self.owners[thread]
            self.event('thread/realtime/closed', thread, reason='requested')
            return {'stopped': True}
        raise AssertionError(f'unexpected backend operation: {method}')


class GuardedTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='jev-guarded-media-')
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        helper = root / 'helper'
        helper.write_text(HELPER)
        helper.chmod(0o700)
        self.config = validate_transport_config({
            'helper': str(helper), 'build_commit': '0' * 40,
            'selection': {'microphone': 'existing-input', 'speaker': 'existing-output', 'channel': [1]},
            'controls': {'microphoneMuted': False, 'speakerSuppressed': False},
        }, root)
        self.targets = [target('a'), target('b')]
        self.backend = GuardedBackend(self.targets)
        self.panes = FakeDriver(self.backend, FakeMedia())
        self.transport = GuardedVoiceTransport(self.backend, self.panes, self.config, timeout=.5)
        self.store = StateStore(root / 'state.db')
        self.addCleanup(self.store.close)
        self.addCleanup(self.transport.close)
        self.scheduled = []
        self.controller = VoiceSwitchController(
            Registry(self.targets), self.store, self.backend, self.transport, self.transport,
            timeout=.5, home='a', clock=lambda: 1_800_032_400,
            schedule=lambda delay, callback: self.scheduled.append(callback),
            notice_policy={'speaking_grace_seconds': 0},
        )
        self.controller.initialize_no_owner(known_empty=True)

    def test_start_failure_reports_stage_and_keeps_bounded_stderr_private(self):
        import shutil
        source = HELPER.replace("    response = {", "    if kind == 'startTransport':\n        sys.stderr.write('x' * 20000 + 'PRIVATE_DIAGNOSTIC_SENTINEL')\n        sys.stderr.flush()\n    response = {")
        source = source.replace("'startTransport': {'type': 'offer', 'sdp': 'synthetic-offer'}",
                                "'startTransport': {'type': 'error'}")
        Path(self.config['helper']).write_text(source)
        result = self.controller.start('a')
        diagnostic = result['detail']['voice_diagnostic']
        self.assertEqual(diagnostic['stage'], 'startTransport')
        self.assertEqual(diagnostic['error_class'], 'ValueError')
        self.assertNotIn('PRIVATE_DIAGNOSTIC_SENTINEL', json.dumps(result))
        path = Path(diagnostic['private_diagnostic_path'])
        self.addCleanup(shutil.rmtree, path.parent)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        record = json.loads(path.read_text())
        self.assertLessEqual(len(record['stderr_tail'].encode()), 8192)
        self.assertTrue(record['stderr_tail'].endswith('PRIVATE_DIAGNOSTIC_SENTINEL'))
        self.assertEqual(self.backend.requests, [])

    def test_runtime_control_service_dispatch_reaches_owned_helper(self):
        from team_runtime.voice_switching import ControlService
        self.controller.start('a')
        state = self.controller.status()
        service = object.__new__(ControlService)
        service.controller = self.controller
        result = service.dispatch('audio_controls', {
            'generation': state['generation'], 'session_id': state['audio']['session_id'],
            'helper_identity': state['audio']['helper_identity'],
            'controls': {'speakerSuppressed': True},
        })
        self.assertEqual(result['result'], 'audio_controls_applied')
        self.assertTrue(self.transport.calls['a']['controls']['speakerSuppressed'])
        self.assertFalse(self.transport.calls['a']['controls']['microphoneMuted'])

    def test_runtime_controls_cli_requires_and_forwards_exact_fence(self):
        from unittest.mock import patch
        from team_runtime.voice_switching import main
        with patch('team_runtime.voice_switching.request_control', return_value={'ok': True}) as request:
            with patch('builtins.print'):
                self.assertEqual(main(['audio-controls', '--socket', '/tmp/disposable',
                    '--generation', '7', '--session-id', 'attempt', '--helper-identity', '123:456',
                    '--speaker-suppressed', 'on']), 0)
            self.assertEqual(request.call_args.args[2], {
                'generation': 7, 'session_id': 'attempt', 'helper_identity': '123:456',
                'controls': {'speakerSuppressed': True}})

    def test_runtime_speaker_control_is_fenced_and_does_not_stop_agent_or_microphone(self):
        self.controller.start('a')
        state = self.controller.status()
        audio = state['audio']
        before = len(self.backend.requests)
        result = self.controller.audio_controls(state['generation'], audio['session_id'],
            audio['helper_identity'], {'speakerSuppressed': True})
        self.assertEqual(result['audio']['controls'], {'microphoneMuted': False, 'speakerSuppressed': True})
        self.assertEqual(len(self.backend.requests), before)
        self.assertEqual(self.controller.status()['status'], 'confirmed')
        self.controller.switch('b')
        with self.assertRaises(SwitchRefused):
            self.controller.audio_controls(state['generation'], audio['session_id'],
                audio['helper_identity'], {'speakerSuppressed': False})
        self.assertFalse(self.controller.status()['audio']['controls']['speakerSuppressed'])

    def test_runtime_control_ambiguous_ack_is_not_retried(self):
        self.controller.start('a')
        state = self.controller.status()
        audio = state['audio']
        helper = self.transport.calls['a']['helper']
        original = helper.exchange
        attempts = []
        def ambiguous(message, expected):
            if message['type'] == 'setAudioControls':
                attempts.append(message)
                raise TimeoutError('lost acknowledgement')
            return original(message, expected)
        helper.exchange = ambiguous
        for _ in range(2):
            with self.assertRaises(SwitchRefused):
                self.controller.audio_controls(state['generation'], audio['session_id'],
                    audio['helper_identity'], {'speakerSuppressed': True})
        self.assertEqual(len(attempts), 1)
        self.assertTrue(self.controller.status()['audio']['uncertain'])

    def test_runtime_control_rejects_wrong_helper_even_in_current_generation(self):
        self.controller.start('a')
        state = self.controller.status()
        with self.assertRaises(SwitchRefused):
            self.controller.audio_controls(state['generation'], state['audio']['session_id'],
                'old-helper', {'speakerSuppressed': True})
        self.assertFalse(self.controller.status()['audio']['controls']['speakerSuppressed'])

    def test_roundtrip_preserves_background_work_and_routes_notice_once(self):
        self.assertEqual(self.controller.start('a')['result'], 'switched')
        source_id = self.backend.owners[self.targets[0].thread_id]
        can_finish = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            work = pool.submit(lambda: (can_finish.wait(2), 'completed original task'))
            self.assertEqual(self.controller.switch('b')['owner'], 'Phase F')
            can_finish.set()
            self.assertEqual(work.result(2), (True, 'completed original task'))
        notice = {'notice_id': 'reviewed-1', 'source': 'background_supervisor', 'kind': 'result',
                  'label': 'Background work', 'expires_at': 1_800_032_500, 'receipt_validated': True}
        self.controller.queue_notice(notice)
        while self.scheduled:
            self.scheduled.pop(0)()
        self.controller.queue_notice(notice)
        self.assertEqual(len(self.backend.voiced), 1)
        self.assertEqual(self.backend.voiced[0][0], 'b')
        self.assertEqual(self.backend.injected[0][0], 'a')
        returned = self.controller.return_()
        self.assertEqual((returned['owner'], returned['return_to']), ('Orchestrator', []))
        self.assertNotEqual(source_id, self.backend.owners[self.targets[0].thread_id])
        self.assertEqual(self.panes.started, [])
        self.assertEqual([method for method, _ in self.backend.requests], [
            'thread/realtime/startIfIdle', 'thread/realtime/stopIfSession',
            'thread/realtime/startIfIdle', 'thread/realtime/stopIfSession',
            'thread/realtime/startIfIdle',
        ])
        starts = [p for method, p in self.backend.requests if method.endswith('startIfIdle')]
        self.assertEqual(len({p['realtimeSessionId'] for p in starts}), 3)
        self.assertTrue(all(p['includeStartupContext'] and not p['clientManagedHandoffs'] for p in starts))

    def test_old_server_refuses_without_legacy_fallback(self):
        self.backend.supported = False
        result = self.controller.start('a')
        self.assertEqual((result['result'], result['status']), ('failed', 'no_owner'))
        self.assertEqual([m for m, _ in self.backend.requests], ['thread/realtime/startIfIdle'])
        self.assertEqual(self.transport.calls, {})
        self.assertEqual(self.panes.started, [])

    def test_installed_old_server_refuses_guard_before_backend_effect(self):
        import test_voice_switch_native as native
        from team_runtime.voice_switching import CodexAppServer
        fixture = native.NativeDisposableSwitchTests('test_phone_relay_as_media_endpoint_of_the_same_native_sessions')
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        backend = CodexAppServer(fixture.backend_socket)
        self.addCleanup(backend.close)
        thread = backend.call('thread/start', {'cwd': str(fixture.work),
                              'approvalPolicy': 'never', 'sandbox': 'danger-full-access'})['thread']['id']
        after = backend.sequence
        backend.call('turn/start', {'threadId': thread, 'input': native.user_text('materialize synthetic thread')})
        self.assertIsNotNone(backend.wait('turn/completed', thread, after, 10))
        item = replace(self.targets[0], thread_id=thread, cwd=str(fixture.work))
        transport = GuardedVoiceTransport(backend, self.panes, self.config, timeout=1)
        self.addCleanup(transport.close)
        controller = VoiceSwitchController(Registry([item]), self.store, backend, transport, transport,
                                           timeout=1, home='a')
        controller.initialize_no_owner(known_empty=True)
        result = controller.start('a')
        self.assertEqual((result['result'], result['status']), ('failed', 'no_owner'))
        self.assertEqual(fixture.provider.calls, 0)
        self.assertEqual(fixture.provider.ws_connections, 0)
        self.assertEqual(backend.active, set())
        self.assertEqual(transport.calls, {})
        self.assertEqual(self.panes.started, [])

    def test_destination_closed_before_readiness_never_commits(self):
        def close(backend, thread):
            del backend.owners[thread]
            backend.event('thread/realtime/closed', thread, reason='transport_closed')
        self.backend.on_start = close
        result = self.controller.start('a')
        self.assertEqual((result['result'], result['status']), ('failed', 'no_owner'))
        self.assertEqual(self.transport.calls, {})
        self.assertEqual(self.panes.focused, [])
        self.assertEqual(self.controller.status()['status'], 'no_owner')

    def test_destination_closed_during_focus_never_commits_return_stack(self):
        self.controller.start('a')
        original_focus = self.panes.focus
        def focus(item):
            original_focus(item)
            del self.backend.owners[item.thread_id]
            self.backend.event('thread/realtime/closed', item.thread_id, reason='transport_closed')
        self.panes.focus = focus
        result = self.controller.switch('b')
        self.assertEqual((result['result'], result['status']), ('failed', 'no_owner'))
        self.assertEqual(result['return_to'], [])
        self.assertEqual(self.transport.calls, {})

    def _switch_with_dead_destination_media(self, focus_raises):
        self.assertEqual(self.controller.start('a')['result'], 'switched')
        original_stack = self.store.load()['return_stack']
        def focus(item):
            helper = self.transport.calls[item.key]['helper']
            helper.process.terminate()
            helper.process.wait(timeout=2)
            if focus_raises:
                raise RuntimeError('focus failed after helper exit')
        self.panes.focus = focus
        result = self.controller.switch('b')
        self.assertEqual((result['result'], result['status']), ('failed', 'unknown'))
        self.assertEqual(result['detail']['reason'], 'target_media_lost_before_commit')
        self.assertEqual(self.store.load()['return_stack'], original_stack)
        self.assertEqual(self.transport.active_media_processes(self.targets[1]), set())
        self.assertIn(self.targets[1].thread_id, self.backend.active)
        self.assertNotIn('focus', result)
        self.assertEqual(self.controller.status()['status'], 'unknown')

    def test_dead_destination_media_during_focus_never_commits(self):
        self._switch_with_dead_destination_media(False)

    def test_dead_destination_media_during_failed_focus_never_commits(self):
        self._switch_with_dead_destination_media(True)

    def test_foreign_start_during_focus_closes_only_owned_media(self):
        def focus(item):
            self.backend.owners[item.thread_id] = 'foreign'
            self.backend.event('thread/realtime/started', item.thread_id, realtimeSessionId='foreign')
        self.panes.focus = focus
        result = self.controller.start('a')
        self.assertEqual(result['status'], 'conflict')
        self.assertEqual(self.backend.owners[self.targets[0].thread_id], 'foreign')
        self.assertEqual(self.transport.calls, {})
        self.assertFalse(any(method.endswith('stopIfSession') for method, _ in self.backend.requests))

    def test_guarded_stop_does_not_stop_a_replacement(self):
        self.controller.start('a')
        call = self.transport.calls['a']
        self.backend.owners[self.targets[0].thread_id] = 'foreign-replacement'
        with self.assertRaises(SwitchRefused) as caught:
            self.transport.release(self.targets[0], call['helper'].identity)
        self.assertEqual(caught.exception.code, 'source_session_changed')
        self.assertEqual(self.backend.owners[self.targets[0].thread_id], 'foreign-replacement')
        self.assertIsNotNone(call['helper'].process.poll())
        self.assertEqual(self.transport.calls, {})

    def test_foreign_start_during_startup_is_preserved(self):
        def replace(backend, thread):
            backend.owners[thread] = 'foreign'
            backend.event('thread/realtime/started', thread, realtimeSessionId='foreign')
        self.backend.on_start = replace
        result = self.controller.start('a')
        self.assertEqual(result['status'], 'conflict')
        self.assertEqual(self.backend.owners[self.targets[0].thread_id], 'foreign')
        self.assertEqual(self.transport.calls, {})
        self.assertFalse(any(method.endswith('stopIfSession') for method, _ in self.backend.requests))

    def test_ambiguous_start_never_retries_or_claims_readiness(self):
        self.backend.start_timeout = True
        result = self.controller.start('a')
        self.assertEqual(result['status'], 'start_requested')
        self.assertEqual(self.controller.status()['status'], 'start_requested')
        self.assertEqual(len(self.backend.requests), 1)
        self.assertEqual(self.transport.calls, {})
        self.assertEqual(self.panes.focused, [])

    def test_helper_loss_invalidates_confirmed_owner(self):
        self.controller.start('a')
        call = self.transport.calls['a']
        call['helper'].process.terminate()
        call['helper'].process.wait(timeout=2)
        deadline = time.monotonic() + 2
        while self.transport.calls and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual(self.controller.status()['status'], 'unknown')
        self.assertEqual(len(self.backend.requests), 1)

    def test_failed_controls_never_commit_readiness(self):
        helper = Path(self.config['helper'])
        helper.write_text(HELPER.replace("'type': 'audioControlsApplied'", "'type': 'unexpected'"))
        result = self.controller.start('a')
        self.assertEqual(result['status'], 'start_requested')
        self.assertEqual(self.transport.calls, {})
        self.assertFalse(any(e['event'] == 'ready' for e in self.transport.events))
        self.assertEqual(self.panes.focused, [])

    def test_guarded_config_is_explicit_and_legacy_config_stays_supported(self):
        example = json.loads(Path('docs/voice-switch.example.json').read_text())
        path = Path(self.temp.name) / 'config.json'
        path.write_text(json.dumps(example))
        self.assertEqual(load_config(path)['version'], 2)
        example.update(version=3, transport=self.config)
        path.write_text(json.dumps(example))
        self.assertEqual(load_config(path)['transport'], self.config)
        del example['transport']
        path.write_text(json.dumps(example))
        with self.assertRaises(ValueError):
            load_config(path)

    def test_wrong_ready_session_cannot_commit(self):
        self.controller.start('a')
        self.backend.start_timeout = True
        result = self.controller.switch('b')
        self.assertEqual(result['status'], 'start_requested')
        with self.transport.condition:
            self.transport.events.append({'event': 'ready', 'target': 'b', 'session_id': 'stale',
                                          'pid': 1, 'started': '1', '_seq': self.transport.sequence + 1})
        with self.assertRaises(SwitchRefused) as caught:
            self.controller.status()
        self.assertEqual(caught.exception.code, 'stale_media_session')


if __name__ == '__main__':
    unittest.main()
