from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest

from websockets.asyncio.server import serve

from pane_identity import process_identity
from team_runtime.voice_switching import (
    CodexAppServer,
    MediaTelemetry,
    Registry,
    StateStore,
    Target,
    TmuxVoiceDriver,
    VoiceSwitchController,
)


FAKE_MEDIA = r'''#!/usr/bin/python3
import json,os,socket,struct,sys,time

def exact(count):
    data=b''
    while len(data)<count:
        part=sys.stdin.buffer.read(count-len(data))
        if not part: raise EOFError
        data+=part
    return data

def send(message):
    data=json.dumps(message,separators=(',',':')).encode()
    sys.stdout.buffer.write(struct.pack('>I',len(data))+data)
    sys.stdout.buffer.flush()

def telemetry(event):
    path=os.path.expanduser('~/.local/state/jev-voice-switch/telemetry.sock')
    started=open(f'/proc/{os.getpid()}/stat').read().rsplit(')',1)[1].split()[19]
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as client:
            client.sendto(json.dumps({'event':event,'pid':os.getpid(),'started':started},separators=(',',':')).encode(),path)
    except OSError:
        pass

transport=False
devices=False
controls=False
try:
    while True:
        size=struct.unpack('>I',exact(4))[0]
        message=json.loads(exact(size))
        kind=message['type']
        with open(os.path.expanduser('~/fake-media.log'),'a') as log: log.write(kind+'\n')
        if kind=='hello': response={'type':'ready'}
        elif kind=='initializeRuntime': response={'type':'runtimeReady'}
        elif kind=='listDevices': response={'type':'deviceList','devices':[{'name':'Synthetic','channels':1,'isDefault':True}]}
        elif kind=='startTransport': response={'type':'offer','sdp':'v=synthetic-offer\r\n'}
        elif kind=='applyAnswer': transport=True; response={'type':'transportReady'}
        elif kind=='openDevices': devices=True; response={'type':'devicesOpened'}
        elif kind=='setAudioControls': controls=True; response={'type':'audioControlsApplied'}
        elif kind=='inspectAudio': response={'type':'audioState','state':{'microphonePeak':0,'speakerPeak':0}}
        elif kind=='close':
            response={'type':'closed'}
            send(response)
            telemetry('closed')
            time.sleep(.2)
            break
        else: raise ValueError(kind)
        send(response)
        if transport and devices and controls:
            telemetry('ready')
            transport=devices=controls=False
except EOFError:
    pass
'''


def response_text(body):
    for item in reversed(body.get('input') or []):
        if item.get('role') == 'user':
            content = item.get('content') or []
            for part in reversed(content if isinstance(content, list) else []):
                if isinstance(part, dict) and isinstance(part.get('text'), str):
                    return part['text']
    return ''


class Provider:
    def __init__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                body = b'{"models":[],"data":[]}'
                self.send_response(200)
                self.send_header('content-type', 'application/json')
                self.send_header('content-length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get('content-length') or 0))
                if self.path.rstrip('/').endswith(('/realtime/calls', '/live')):
                    outer.calls += 1
                    body = b'v=synthetic-answer\r\n'
                    self.send_response(200)
                    self.send_header('content-type', 'application/sdp')
                    self.send_header('location', '/v1/realtime/calls/rtc_synthetic')
                    self.send_header('content-length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if not self.path.rstrip('/').endswith('/responses'):
                    self.send_response(404)
                    self.end_headers()
                    return
                request = json.loads(raw or b'{}')
                text = response_text(request)
                outer.responses.append(text)
                delay = 1.2 if 'SLOW' in text else 0
                response_id = f'resp_{time.time_ns()}'
                self.send_response(200)
                self.send_header('content-type', 'text/event-stream')
                self.end_headers()
                event = {'type': 'response.created', 'response': {'id': response_id}}
                self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()
                time.sleep(delay)
                for event in (
                    {'type': 'response.output_item.done', 'item': {
                        'type': 'message', 'role': 'assistant', 'id': f'msg_{response_id}',
                        'content': [{'type': 'output_text', 'text': f'ack: {text}'}],
                    }},
                    {'type': 'response.completed', 'response': {'id': response_id, 'usage': {
                        'input_tokens': 0, 'input_tokens_details': None, 'output_tokens': 0,
                        'output_tokens_details': None, 'total_tokens': 0,
                    }}},
                ):
                    self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()

        self.responses = []
        self.calls = 0
        self.http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.http_thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.stop_event = threading.Event()
        self.ws_ready = threading.Event()
        self.ws_port = []
        self.ws_thread = threading.Thread(target=lambda: asyncio.run(self._websocket()), daemon=True)

    async def _websocket(self):
        async def handler(websocket):
            try:
                async for raw in websocket:
                    message = json.loads(raw)
                    if message.get('type') == 'session.update':
                        await websocket.send(json.dumps({
                            'type': 'session.updated',
                            'session': {'id': 'synthetic', 'instructions': ''},
                        }))
            except Exception:
                pass

        async with serve(handler, '127.0.0.1', 0) as server:
            self.ws_port.append(server.sockets[0].getsockname()[1])
            self.ws_ready.set()
            while not self.stop_event.is_set():
                await asyncio.sleep(.02)

    def start(self):
        self.http_thread.start()
        self.ws_thread.start()
        if not self.ws_ready.wait(5):
            raise RuntimeError('synthetic realtime provider did not start')

    @property
    def http_url(self):
        return f'http://127.0.0.1:{self.http.server_address[1]}/v1'

    @property
    def ws_url(self):
        return f'ws://127.0.0.1:{self.ws_port[0]}/v1'

    def stop(self):
        self.stop_event.set()
        self.http.shutdown()
        self.http.server_close()


def user_text(text):
    return [{'type': 'text', 'text': text, 'text_elements': []}]


@unittest.skipUnless(shutil.which('codex') and shutil.which('tmux') and shutil.which('ss'),
                     'Codex, tmux and ss are required')
class NativeDisposableSwitchTests(unittest.TestCase):
    def setUp(self):
        if subprocess.run(['codex', '--version'], capture_output=True, text=True).stdout.strip() != 'codex-cli 0.167.0':
            self.skipTest('native switch proof is pinned to Codex 0.167.0')
        self.temporary = tempfile.TemporaryDirectory(prefix='jev-native-switch-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.provider = Provider()
        self.provider.start()
        self.addCleanup(self.provider.stop)
        self.codex_home = self.root / 'codex-home'
        self.home = self.root / 'home'
        self.work = self.root / 'work'
        self.work.mkdir()
        self.codex_home.mkdir()
        self.home.mkdir()
        self.backend_socket = self.root / 'codex-daemon-test.sock'
        self.tmux_socket = self.root / 'tmux.sock'
        self.telemetry_socket = self.home / '.local/state/jev-voice-switch/telemetry.sock'
        self.release = self.root / 'release'
        (self.release / 'bin').mkdir(parents=True)
        (self.release / 'codex-resources/voice/bin').mkdir(parents=True)
        (self.release / 'codex-resources/voice/lib').mkdir()
        installed = Path(shutil.which('codex')).resolve()
        os.link(installed, self.release / 'bin/codex')
        (self.release / 'codex-package.json').write_text(json.dumps({
            'layoutVersion': 1, 'version': '0.167.0', 'target': 'x86_64-unknown-linux-musl',
            'variant': 'codex', 'entrypoint': 'bin/codex', 'execServer': 'bin/codex-exec-server',
            'resourcesDir': 'codex-resources', 'pathDir': 'codex-path',
        }))
        helper = self.release / 'codex-resources/voice/bin/codex-voice-host'
        helper.write_text(FAKE_MEDIA)
        helper.chmod(0o700)
        (self.release / 'codex-resources/voice/lib/libgstreamer-1.0.so.0').touch()
        (self.codex_home / 'config.toml').write_text(f'''
model = "mock-model"
approval_policy = "never"
sandbox_mode = "read-only"
model_provider = "mock"
experimental_realtime_ws_base_url = "{self.provider.ws_url}"
experimental_realtime_webrtc_call_base_url = "{self.provider.http_url}"
experimental_realtime_ws_startup_context = "synthetic startup context"

[model_providers.mock]
name = "Synthetic"
base_url = "{self.provider.http_url}"
wire_api = "responses"
env_key = "NATIVE_SWITCH_DUMMY_KEY"
request_max_retries = 0
stream_max_retries = 0
supports_websockets = false
''')
        self.environment = {key: value for key, value in os.environ.items()
                            if not key.startswith(('OPENAI', 'CODEX'))}
        self.environment.update(
            CODEX_HOME=str(self.codex_home),
            HOME=str(self.home),
            NATIVE_SWITCH_DUMMY_KEY='synthetic-not-a-credential',
            PATH=str(self.release / 'bin') + os.pathsep + self.environment['PATH'],
        )
        self.server_log = open(self.root / 'app-server.log', 'w')
        self.addCleanup(self.server_log.close)
        self.server = subprocess.Popen(
            [str(self.release / 'bin/codex'), 'app-server', '--listen', f'unix://{self.backend_socket}'],
            cwd=self.work, env=self.environment, stdout=self.server_log, stderr=subprocess.STDOUT,
        )
        self.addCleanup(self.stop_server)
        for _ in range(200):
            if self.backend_socket.exists():
                break
            time.sleep(.025)
        else:
            self.fail('disposable app-server did not create its socket')

    def stop_server(self):
        subprocess.run(['tmux', '-S', str(self.tmux_socket), 'kill-server'],
                       capture_output=True, timeout=5)
        if self.server.poll() is None:
            self.server.terminate()
            try:
                self.server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.server.kill()
                self.server.wait()

    def tmux(self, *arguments, check=True):
        return subprocess.run(['tmux', '-S', str(self.tmux_socket), *arguments],
                              capture_output=True, text=True, timeout=10, check=check,
                              env=self.environment)

    def wait_identity(self, pane_id, thread_id):
        deadline = time.monotonic() + 15
        last = None
        while time.monotonic() < deadline:
            output = self.tmux('display-message', '-p', '-t', pane_id,
                               '#{pane_pid}\t#{pane_title}').stdout.strip()
            pid, title = output.split('\t', 1)
            last = process_identity(pid, title=title, codex_home=self.codex_home)
            if last['thread_id'] == thread_id:
                return last
            time.sleep(.1)
        self.fail(f'native pane identity did not resolve: {last}')

    def assert_disposable_environment(self, pane_id):
        pid = self.tmux('display-message', '-p', '-t', pane_id, '#{pane_pid}').stdout.strip()
        entries = (Path('/proc') / pid / 'environ').read_bytes().split(b'\0')
        environment = dict(entry.split(b'=', 1) for entry in entries if b'=' in entry)
        self.assertEqual(environment[b'CODEX_HOME'], os.fsencode(self.codex_home))
        self.assertEqual(environment[b'HOME'], os.fsencode(self.home))
        self.assertEqual(environment[b'NATIVE_SWITCH_DUMMY_KEY'], b'synthetic-not-a-credential')

    def test_cli_a_to_b_to_a_with_real_thread_and_pane_identities(self):
        setup = CodexAppServer(self.backend_socket, 10)
        self.addCleanup(setup.close)
        start = {'cwd': str(self.work), 'approvalPolicy': 'never', 'sandbox': 'read-only'}
        a = setup.call('thread/start', dict(start))['thread']['id']
        b = setup.call('thread/start', dict(start))['thread']['id']
        setup.call('thread/name/set', {'threadId': a, 'name': 'synthetic-central'})
        setup.call('thread/name/set', {'threadId': b, 'name': 'synthetic-phase-f'})
        for thread_id, text in ((a, 'materialize A'), (b, 'materialize B')):
            after = setup.sequence
            setup.call('turn/start', {'threadId': thread_id, 'input': user_text(text)})
            self.assertIsNotNone(setup.wait('turn/completed', thread_id, after, 10))

        base = [str(self.release / 'bin/codex'), '-c', 'tui.terminal_title=["session-id"]', 'resume']
        command_a = [*base, a, '--remote', f'unix://{self.backend_socket}']
        command_b = [*base, b, '--remote', f'unix://{self.backend_socket}']
        self.tmux('new-session', '-d', '-s', 'main', '-n', 'A', '-x', '160', '-y', '50',
                  '-c', str(self.work), *command_a)
        self.tmux('new-window', '-d', '-t', 'main', '-n', 'B', '-c', str(self.work), *command_b)
        panes = self.tmux('list-panes', '-a', '-F',
                          '#{window_name}\t#{window_id}\t#{pane_id}').stdout.strip().splitlines()
        found = {name: (window_id, pane_id) for name, window_id, pane_id
                 in (row.split('\t') for row in panes)}
        identity_a = self.wait_identity(found['A'][1], a)
        identity_b = self.wait_identity(found['B'][1], b)
        self.assert_disposable_environment(found['A'][1])
        self.assert_disposable_environment(found['B'][1])

        media = MediaTelemetry(self.telemetry_socket)
        self.addCleanup(media.close)
        backend = CodexAppServer(self.backend_socket, 10)
        self.addCleanup(backend.close)
        driver = TmuxVoiceDriver('codex-cli 0.167.0')
        targets = [
            Target('a', 'Orchestrator', ('central',), a, str(self.work), 'shared',
                   str(self.tmux_socket), 'main', found['A'][0], found['A'][1],
                   identity_a['process'], str(self.codex_home)),
            Target('b', 'Phase F', ('phase f',), b, str(self.work), 'shared',
                   str(self.tmux_socket), 'main', found['B'][0], found['B'][1],
                   identity_b['process'], str(self.codex_home)),
        ]
        store = StateStore(self.root / 'voice-state.sqlite3')
        self.addCleanup(store.close)
        controller = VoiceSwitchController(
            Registry(targets), store, backend, driver, media, timeout=10, recover=False,
        )
        controller.initialize_no_owner(known_empty=True)
        started = controller.start('central')
        if started['result'] != 'switched':
            self.server_log.flush()
            started['app_server_log'] = (self.root / 'app-server.log').read_text(errors='replace')[-4000:]
            started['media_log'] = (self.home / 'fake-media.log').read_text(errors='replace') if (self.home / 'fake-media.log').exists() else ''
            started['media_events'] = list(media.events)
            started['screen'] = self.tmux('capture-pane', '-p', '-t', found['A'][1]).stdout[-2000:]
        self.assertEqual(started['result'], 'switched', started)

        after = setup.sequence
        running = setup.call('turn/start', {
            'threadId': a, 'input': user_text('background task SLOW'),
        })['turn']['id']
        self.assertIsNotNone(setup.wait('turn/started', a, after, 5), running)
        switched = controller.switch('phase f', 'synthetic meeting prep')
        if switched['result'] != 'switched':
            switched['media_events'] = list(media.events)
            switched['media_log'] = (self.home / 'fake-media.log').read_text(errors='replace')
        self.assertEqual(switched['result'], 'switched', switched)
        self.assertEqual(switched['owner'], 'Phase F')
        completed = setup.wait('turn/completed', a, after, 10)
        self.assertIsNotNone(completed)
        self.assertEqual(completed['params']['turn']['id'], running)
        returned = controller.return_()
        self.assertEqual(returned['result'], 'switched', returned)
        self.assertEqual(returned['owner'], 'Orchestrator')
        self.assertEqual(returned['return_to'], [])
        self.assertGreaterEqual(self.provider.calls, 3)


if __name__ == '__main__':
    unittest.main()

