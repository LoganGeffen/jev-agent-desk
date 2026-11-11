from dataclasses import replace
import time
import unittest

import test_voice_transport as guarded
from test_voice_switching import FakeMedia
from team_runtime.voice_switching import Registry, SwitchRefused


class NativeAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = guarded.GuardedTransportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.controller = self.fixture.controller
        self.transport = self.fixture.transport
        self.native = FakeMedia()
        self.transport.native_telemetry = self.native
        self.home = self.fixture.targets[0]
        self.worker = replace(self.fixture.targets[1], backend_mode='standalone')
        self.controller.registry = Registry([self.home, self.worker])
        self.started = []

        def start(target):
            self.fixture.panes.validate(target)
            self.started.append(target)
            self.fixture.panes.active_media.add(target.key)
            self.native.emit('ready', target)

        def release(target, identity):
            if identity not in self.fixture.panes.active_media_processes(target):
                raise SwitchRefused('source_media_changed', 'Wrong helper')
            self.native.released.append(identity)
            self.fixture.panes.active_media.discard(target.key)
            self.native.emit('closed', target)

        self.fixture.panes.start = start
        self.native.release = release

    def native_home_start(self, ready=True):
        session = 'native-home-session'
        self.fixture.backend.owners[self.home.thread_id] = session
        self.fixture.backend.event('thread/realtime/started', self.home.thread_id, realtimeSessionId=session)
        self.fixture.panes.active_media.add(self.home.key)
        if ready:
            self.native.emit('ready', self.home)
        return session

    def test_f8_admission_then_exact_standalone_and_return(self):
        self.native_home_start()
        status = self.controller.status()
        self.assertEqual(status['status'], 'confirmed')
        self.assertEqual(status['detail']['reason'], 'native_f8_readiness_admitted')
        self.assertFalse(status['audio']['controls_supported'])
        result = self.controller.switch(self.worker.key)
        self.assertEqual(result['status'], 'confirmed')
        self.assertEqual(result['owner'], self.worker.label)
        self.assertEqual(result['ownership_scope'], 'native_media_only')
        self.assertEqual(self.started, [self.worker])
        self.assertIsNone(self.controller.status()['audio']['session_id'])
        self.assertFalse(any(params.get('threadId') == self.worker.thread_id
                             for _, params in self.fixture.backend.requests))
        result = self.controller.return_()
        self.assertEqual(result['owner'], self.home.label)
        self.assertEqual(result['return_context'], 'queued_for_backing')
        self.assertIn(self.worker.thread_id, self.fixture.backend.injected[-1][1])
        self.assertIn('native_read_session', self.fixture.backend.injected[-1][1])
        self.assertEqual(self.native.released, ['97:1', '98:1'])
        self.assertEqual(result['status'], 'confirmed')

    def test_existing_call_without_readiness_is_not_fabricated_and_later_receipt_admits(self):
        self.native_home_start(ready=False)
        self.assertEqual(self.controller.status()['status'], 'conflict')
        self.assertEqual(self.native.released, [])
        self.native.emit('ready', self.home)
        self.assertEqual(self.controller.status()['status'], 'confirmed')
        self.assertEqual(self.fixture.backend.requests, [])

    def test_old_or_wrong_helper_readiness_cannot_admit(self):
        self.native.emit('ready', self.home)
        self.native_home_start(ready=False)
        self.assertEqual(self.controller.status()['status'], 'conflict')
        self.native.emit('ready', self.worker)
        self.assertEqual(self.controller.status()['status'], 'conflict')
        self.assertEqual(self.native.released, [])

    def test_changed_standalone_pane_refuses_before_source_release(self):
        self.native_home_start()
        self.controller.status()
        self.fixture.panes.wrong.add(self.worker.key)
        with self.assertRaises(SwitchRefused):
            self.controller.switch(self.worker.key)
        self.assertEqual(self.native.released, [])
        self.assertEqual(self.started, [])

    def test_late_native_readiness_is_observed_without_repeating_f8(self):
        self.native_home_start()
        self.controller.status()

        def start_without_ready(target):
            self.started.append(target)
            self.fixture.panes.active_media.add(target.key)

        self.fixture.panes.start = start_without_ready
        self.assertEqual(self.controller.switch(self.worker.key)['status'], 'start_requested')
        self.native.emit('ready', self.worker)
        self.assertEqual(self.controller.status()['status'], 'confirmed')
        self.assertEqual(self.started, [self.worker])

    def test_native_controls_are_explicitly_unavailable(self):
        session = self.native_home_start()
        status = self.controller.status()
        with self.assertRaises(SwitchRefused):
            self.controller.audio_controls(status['generation'], session, '97:1', {'speakerSuppressed': True})
        self.assertEqual(self.native.released, [])


if __name__ == '__main__':
    unittest.main()
