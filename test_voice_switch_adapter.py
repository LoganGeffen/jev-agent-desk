import io
import json
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import unittest

from tools.codex_voice_launcher import proxy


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
        outgoing.close()
        worker.join(5)
        incoming.close()
        responses.close()
        proxy_output.close()

        self.assertFalse(worker.is_alive())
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


if __name__ == '__main__':
    unittest.main()
