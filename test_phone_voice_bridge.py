from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from tools import codex_voice_launcher, phone_voice_bridge

BRIDGE = Path(__file__).resolve().parent / 'tools/phone_voice_bridge.py'
TOKEN = 'synthetic-phone-token-' + 'x' * 24
ANSWERS = {
    'hello': {'type': 'ready'}, 'initializeRuntime': {'type': 'runtimeReady'},
    'startTransport': {'type': 'offer', 'sdp': 'v=phone-offer'}, 'applyAnswer': {'type': 'transportReady'},
    'openDevices': {'type': 'devicesOpened'}, 'setAudioControls': {'type': 'audioControlsApplied'},
    'close': {'type': 'closed'},
}


def frame(message):
    body = json.dumps(message).encode()
    return struct.pack('>I', len(body)) + body


class FakePhone:
    """Synthetic phone page: answers protocol requests; records every relay message."""

    def __init__(self, port, token=TOKEN, answer=True):
        self.ws = connect(f'ws://127.0.0.1:{port}/ws')
        self.ws.send(json.dumps({'type': 'auth', 'token': token}))
        self.received = []
        self.answer = answer
        self.stale_first = False
        self.thread = None

    def attached(self):
        return json.loads(self.ws.recv(timeout=5))

    def run(self):
        def loop():
            try:
                for raw in self.ws:
                    message = json.loads(raw)
                    self.received.append(message)
                    if not self.answer:
                        continue
                    if self.stale_first:
                        self.stale_first = False
                        self.ws.send(json.dumps({'session': message['session'] + 99, 'requestId': message['requestId'],
                                                 'response': {'type': 'offer', 'sdp': 'stale'}}))
                    self.ws.send(json.dumps({'session': message['session'], 'requestId': message['requestId'],
                                             'response': ANSWERS[message['request']['type']]}))
            except ConnectionClosed:
                pass
        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()
        return self

    def close(self):
        self.ws.close()


class PhoneBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.socket = Path(self.temporary.name) / 'private' / 'relay.sock'
        started = threading.Event()
        self.loop = asyncio.new_event_loop()

        def ready(port, relay):
            self.port, self.relay = port, relay
            started.set()

        def run():
            asyncio.set_event_loop(self.loop)
            self.task = self.loop.create_task(phone_voice_bridge.serve(0, TOKEN, self.socket, ready))
            try:
                self.loop.run_until_complete(self.task)
            except asyncio.CancelledError:
                pass

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(started.wait(5))
        self.addCleanup(lambda: (self.loop.call_soon_threadsafe(self.task.cancel), thread.join(5), self.loop.close()))

    def helper(self):
        process = subprocess.Popen([sys.executable, str(BRIDGE), 'helper', '--socket', str(self.socket)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (process.kill(), process.wait(), process.stdin.close(), process.stdout.close()))
        return process

    @staticmethod
    def exchange(process, message):
        process.stdin.write(frame(message))
        process.stdin.flush()
        header = process.stdout.read(4)
        if not header:
            return None
        return json.loads(process.stdout.read(struct.unpack('>I', header)[0]))

    def test_serves_only_the_phone_page_on_loopback(self):
        with urllib.request.urlopen(f'http://127.0.0.1:{self.port}/phone') as response:
            self.assertIn(b'phone-voice.js', response.read())
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(f'http://127.0.0.1:{self.port}/../ARCHITECTURE.md')
        self.assertEqual(oct(self.socket.stat().st_mode & 0o777), '0o600')

    def test_wrong_token_and_second_phone_are_refused(self):
        intruder = FakePhone(self.port, token='wrong')
        with self.assertRaises(ConnectionClosed) as caught:
            intruder.ws.recv(timeout=5)
        self.assertEqual(caught.exception.rcvd.code, 4401)
        phone = FakePhone(self.port)
        self.addCleanup(phone.close)
        self.assertEqual(phone.attached(), {'type': 'attached'})
        second = FakePhone(self.port)
        with self.assertRaises(ConnectionClosed) as caught:
            second.ws.recv(timeout=5)
        self.assertEqual(caught.exception.rcvd.code, 4409)

    def test_sessions_forward_protocol_drop_stale_replies_and_close_phone_media(self):
        phone = FakePhone(self.port)
        self.addCleanup(phone.close)
        phone.attached()
        phone.run()
        phone.stale_first = True
        first = self.helper()
        self.assertEqual(self.exchange(first, {'type': 'hello', 'protocol': 1}), {'type': 'ready'})
        self.assertEqual(self.exchange(first, {'type': 'startTransport'}), ANSWERS['startTransport'])
        refused = self.helper()
        self.assertIsNone(self.exchange(refused, {'type': 'hello'}))
        self.assertEqual(refused.wait(5), 24)
        first.stdin.close()
        self.assertEqual(first.wait(5), 0)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not any(
                message['request']['type'] == 'close' for message in phone.received):
            time.sleep(.02)
        self.assertEqual([message['request']['type'] for message in phone.received],
                         ['hello', 'startTransport', 'close'])
        self.assertEqual({message['session'] for message in phone.received}, {1})
        second = self.helper()
        self.assertEqual(self.exchange(second, {'type': 'hello'}), {'type': 'ready'})
        self.assertEqual(phone.received[-1]['session'], 2)

    def test_same_session_duplicate_reply_cannot_fulfill_later_request(self):
        phone = FakePhone(self.port, answer=False)
        self.addCleanup(phone.close)
        phone.attached()
        process = self.helper()
        process.stdin.write(frame({'type': 'hello'}))
        process.stdin.flush()
        first = json.loads(phone.ws.recv(timeout=5))
        phone.ws.send(json.dumps({'session': first['session'], 'requestId': first['requestId'],
                                  'response': {'type': 'ready'}}))
        self.assertEqual(phone_voice_bridge.read_frame(process.stdout), {'type': 'ready'})
        process.stdin.write(frame({'type': 'startTransport'}))
        process.stdin.flush()
        second = json.loads(phone.ws.recv(timeout=5))
        self.assertEqual(first['session'], second['session'])
        self.assertNotEqual(first['requestId'], second['requestId'])
        phone.ws.send(json.dumps({'session': first['session'], 'requestId': first['requestId'],
                                  'response': {'type': 'ready'}}))
        phone.ws.send(json.dumps({'session': second['session'], 'requestId': second['requestId'],
                                  'response': ANSWERS['startTransport']}))
        self.assertEqual(phone_voice_bridge.read_frame(process.stdout), ANSWERS['startTransport'])

    def test_second_relay_refuses_before_unlinking_live_socket(self):
        inode = self.socket.stat().st_ino
        token_file = Path(self.temporary.name) / 'token'
        token_file.write_text(TOKEN)
        token_file.chmod(0o600)
        result = subprocess.run([sys.executable, str(BRIDGE), 'serve', '--port', '0',
                                 '--token-file', str(token_file), '--socket', str(self.socket)],
                                capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'already owns socket', result.stderr)
        self.assertEqual(self.socket.stat().st_ino, inode)
        phone = FakePhone(self.port)
        self.addCleanup(phone.close)
        self.assertEqual(phone.attached(), {'type': 'attached'})
        phone.run()
        self.assertEqual(self.exchange(self.helper(), {'type': 'hello'}), {'type': 'ready'})

    def test_phone_disconnect_fails_session_without_replay(self):
        phone = FakePhone(self.port, answer=False)
        phone.attached()
        phone.run()
        process = self.helper()
        process.stdin.write(frame({'type': 'startTransport'}))
        process.stdin.flush()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not phone.received:
            time.sleep(.02)
        phone.close()
        self.assertEqual(process.wait(5), 24)
        reconnected = FakePhone(self.port)
        self.addCleanup(reconnected.close)
        self.assertEqual(reconnected.attached(), {'type': 'attached'})
        reconnected.run()
        time.sleep(.3)
        self.assertEqual(reconnected.received, [])

    def test_helper_without_attached_phone_fails_immediately(self):
        process = self.helper()
        self.assertIsNone(self.exchange(process, {'type': 'hello'}))
        self.assertEqual(process.wait(5), 24)


class EndpointSelectionTests(unittest.TestCase):
    def test_selection_is_owner_only_and_launcher_rejects_shared_files(self):
        with tempfile.TemporaryDirectory() as root:
            endpoint = Path(root) / 'state' / 'media-endpoint.json'
            original = phone_voice_bridge.ENDPOINT_FILE
            phone_voice_bridge.ENDPOINT_FILE = endpoint
            try:
                selected = phone_voice_bridge.select('phone', Path('/private/relay.sock'))
            finally:
                phone_voice_bridge.ENDPOINT_FILE = original
            self.assertEqual(oct(endpoint.stat().st_mode & 0o777), '0o600')
            helper, arguments = codex_voice_launcher.media_endpoint(['ignored'], endpoint)
            self.assertEqual((helper, arguments), (selected['helper'], selected['arguments']))
            os.chmod(endpoint, 0o644)
            with self.assertRaises(RuntimeError):
                codex_voice_launcher.media_endpoint([], endpoint)
            endpoint.unlink()
            self.assertEqual(codex_voice_launcher.media_endpoint(['a'], endpoint),
                             (os.environ.get('CODEX_VOICE_WINDOWS_HELPER', codex_voice_launcher.WINDOWS_HELPER), ['a']))


if __name__ == '__main__':
    unittest.main()
