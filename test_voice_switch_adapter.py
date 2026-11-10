import io
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import team_runtime.voice_switching as switching
from team_runtime.voice_switching import MediaTelemetry, SwitchRefused
from tools.codex_voice_launcher import proxy

LAUNCHER = Path(__file__).resolve().parent / 'tools/codex_voice_launcher.py'


HELPER = r'''
import json,struct,sys

def exact(count):
    data=b''
    while len(data)<count:
        part=sys.stdin.buffer.read(count-len(data))
        if not part: raise EOFError
        data+=part
    return data

responses={
    'hello': {'type':'ready'},
    'initializeRuntime': {'type':'runtimeReady'},
    'startTransport': {'type':'offer','sdp':'synthetic-offer'},
    'applyAnswer': {'type':'transportReady'},
    'openDevices': {'type':'devicesOpened'},
    'setAudioControls': {'type':'audioControlsApplied'},
    'close': {'type':'closed'},
}
try:
    while True:
        size=struct.unpack('>I',exact(4))[0]
        message=json.loads(exact(size))
        response=json.dumps(responses[message['type']],separators=(',',':')).encode()
        sys.stdout.buffer.write(struct.pack('>I',len(response))+response)
        sys.stdout.buffer.flush()
        if message['type']=='close': break
except EOFError:
    pass
'''


def frame(message):
    body = json.dumps(message, separators=(',', ':')).encode()
    return struct.pack('>I', len(body)) + body


def decode_all(data):
    results = []
    stream = io.BytesIO(data)
    while header := stream.read(4):
        size = struct.unpack('>I', header)[0]
        results.append(json.loads(stream.read(size)))
    return results


class AdapterTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.helper = root / 'helper.py'
        self.helper.write_text(HELPER)
        self.telemetry_path = root / 'private' / 'telemetry.sock'
        self.telemetry_path.parent.mkdir(mode=0o700)
        self.receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.receiver.bind(str(self.telemetry_path))
        os.chmod(self.telemetry_path, 0o600)
        self.receiver.settimeout(2)
        self.addCleanup(self.receiver.close)

    def test_proxy_preserves_protocol_and_waits_for_transport_devices_and_controls(self):
        request_read, request_write = os.pipe()
        response_read, response_write = os.pipe()
        incoming = os.fdopen(request_read, 'rb', buffering=0)
        outgoing = os.fdopen(request_write, 'wb', buffering=0)
        responses = os.fdopen(response_read, 'rb', buffering=0)
        proxy_output = os.fdopen(response_write, 'wb', buffering=0)
        result = {}

        def run():
            result['code'] = proxy(
                sys.executable, [str(self.helper)], incoming, proxy_output, self.telemetry_path,
            )

        worker = threading.Thread(target=run)
        worker.start()

        def exchange(request):
            outgoing.write(frame(request))
            header = responses.read(4)
            size = struct.unpack('>I', header)[0]
            return json.loads(responses.read(size))

        observed = [exchange(request)['type'] for request in (
            {'type': 'hello'},
            {'type': 'initializeRuntime'},
            {'type': 'startTransport'},
            {'type': 'openDevices'},
            {'type': 'applyAnswer'},
        )]
        self.receiver.settimeout(.05)
        with self.assertRaises(TimeoutError):
            self.receiver.recv(4096)
        observed.append(exchange({'type': 'setAudioControls'})['type'])
        ready = json.loads(self.receiver.recv(4096))
        observed.append(exchange({'type': 'close'})['type'])
        closed = json.loads(self.receiver.recv(4096))
        worker.join(2)
        exited_before_stdin_eof = not worker.is_alive()
        outgoing.close()
        worker.join(5)
        incoming.close()
        responses.close()
        proxy_output.close()

        self.assertTrue(exited_before_stdin_eof, 'native close waits for exit without closing stdin')
        self.assertFalse(worker.is_alive())
        with self.assertRaises(TimeoutError):
            self.receiver.recv(4096)
        self.assertEqual(result['code'], 0)
        self.assertEqual(observed, [
            'ready', 'runtimeReady', 'offer', 'devicesOpened', 'transportReady',
            'audioControlsApplied', 'closed',
        ])
        events = [ready, closed]
        self.assertEqual([event['event'] for event in events], ['ready', 'closed'])
        self.assertTrue(all(event['pid'] == os.getpid() for event in events))
        self.assertTrue(all(event['started'].isdigit() for event in events))

    def test_missing_telemetry_socket_does_not_change_voice_protocol(self):
        requests = [{'type': 'hello'}, {'type': 'close'}]
        output = io.BytesIO()
        code = proxy(sys.executable, [str(self.helper)], io.BytesIO(b''.join(map(frame, requests))),
                     output, Path(self.temporary.name) / 'missing.sock')
        self.assertEqual(code, 0)
        self.assertEqual(decode_all(output.getvalue()), [{'type': 'ready'}, {'type': 'closed'}])


class ExactMediaReleaseTests(unittest.TestCase):
    """Real launcher processes, real pidfds: release can only reach the confirmed incarnation."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.helper = root / 'helper.py'
        self.helper.write_text(f'#!{sys.executable}\n' + HELPER)
        self.helper.chmod(0o700)
        self.home = root / 'home'
        self.home.mkdir()
        self.media = MediaTelemetry(self.home / '.local/state/jev-voice-switch/telemetry.sock')
        self.addCleanup(self.media.close)
        self.target = SimpleNamespace(label='Orchestrator')
        self.processes = []

    def launch(self):
        environment = {**os.environ, 'HOME': str(self.home), 'CODEX_VOICE_WINDOWS_HELPER': str(self.helper)}
        process = subprocess.Popen([sys.executable, str(LAUNCHER)], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, env=environment)
        self.processes.append(process)
        self.addCleanup(self.reap, process)
        for message in ({'type': 'hello'}, {'type': 'startTransport'}, {'type': 'applyAnswer'},
                        {'type': 'openDevices'}, {'type': 'setAudioControls'}):
            self.exchange(process, message)
        ready = self.wait_event('ready', process.pid)
        return process, f"{ready['pid']}:{ready['started']}"

    @staticmethod
    def exchange(process, message):
        process.stdin.write(frame(message))
        process.stdin.flush()
        header = process.stdout.read(4)
        return json.loads(process.stdout.read(struct.unpack('>I', header)[0]))

    def wait_event(self, kind, pid, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.media.condition:
                found = next((event for event in self.media.events
                              if event['event'] == kind and event['pid'] == pid), None)
            if found:
                return found
            time.sleep(.01)
        self.fail(f'no {kind} telemetry from {pid}')

    @staticmethod
    def reap(process):
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        for stream in (process.stdin, process.stdout):
            stream.close()

    def test_release_closes_exact_bound_launcher_and_its_helper(self):
        process, identity = self.launch()
        self.assertIn(identity, self.media.handles)
        self.media.release(self.target, identity)
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertEqual(process.stdout.read(), b'')
        self.wait_event('closed', process.pid)
        self.assertNotIn(identity, self.media.handles)

    def test_replacement_after_exit_is_never_signalled(self):
        first, first_identity = self.launch()
        first.send_signal(signal.SIGKILL)
        first.wait(timeout=5)
        second, second_identity = self.launch()
        self.assertNotEqual(first_identity, second_identity)
        with self.assertRaises(SwitchRefused) as caught:
            self.media.release(self.target, first_identity)
        self.assertEqual(caught.exception.code, 'source_media_changed')
        time.sleep(.2)
        self.assertIsNone(second.poll())
        self.assertEqual(self.exchange(second, {'type': 'hello'}), {'type': 'ready'})

    def test_normally_closed_media_drops_its_handle(self):
        process, identity = self.launch()
        self.assertEqual(self.exchange(process, {'type': 'close'}), {'type': 'closed'})
        process.stdin.close()
        self.assertEqual(process.wait(timeout=5), 0)
        self.wait_event('closed', process.pid)
        self.assertNotIn(identity, self.media.handles)
        with self.assertRaises(SwitchRefused):
            self.media.release(self.target, identity)

    def test_registry_replacement_cannot_retarget_inflight_release(self):
        first, identity = self.launch()
        second, replacement = self.launch()
        original = switching.pidfd_send_signal

        def interleave(fd, signum):
            self.media._drop_handle(identity)
            self.media._bind_handle(second.pid, replacement)
            original(fd, signum)

        with patch.object(switching, 'pidfd_send_signal', interleave):
            self.media.release(self.target, identity)
        self.assertEqual(first.wait(timeout=5), 0)
        self.assertIsNone(second.poll())
        self.assertEqual(self.exchange(second, {'type': 'hello'}), {'type': 'ready'})

    def test_repeated_release_does_not_interrupt_helper_cleanup(self):
        pid_file = Path(self.temporary.name) / 'helper.pid'
        self.helper.write_text(f'#!{sys.executable}\nimport os,time\n'
                               f'open({str(pid_file)!r}, "w").write(str(os.getpid()))\n'
                               'time.sleep(30)\n')
        environment = {**os.environ, 'HOME': str(self.home), 'CODEX_VOICE_WINDOWS_HELPER': str(self.helper)}
        process = subprocess.Popen([sys.executable, str(LAUNCHER)], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, env=environment)
        self.addCleanup(self.reap, process)
        deadline = time.monotonic() + 5
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        child = int(pid_file.read_text())
        process.send_signal(signal.SIGUSR1)
        time.sleep(.1)
        process.send_signal(signal.SIGUSR1)
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertFalse(Path(f'/proc/{child}').exists())


if __name__ == '__main__':
    unittest.main()
