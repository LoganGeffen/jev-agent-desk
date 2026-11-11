from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest

from websockets.asyncio.server import serve

from pane_identity import process_identity
from team_runtime.voice_switching import (
    CodexAppServer,
    ControlService,
    MediaTelemetry,
    Registry,
    StateStore,
    Target,
    TmuxVoiceDriver,
    VoiceSwitchController,
)


SWITCH_REQUEST = 'Please switch to Phase F for synthetic meeting prep.'
RETURN_REQUEST = 'Please return to the orchestrator.'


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
        elif kind=='applyAnswer': response={'type':'transportReady'}
        elif kind=='openDevices': response={'type':'devicesOpened'}
        elif kind=='setAudioControls': response={'type':'audioControlsApplied'}
        elif kind=='inspectAudio': response={'type':'audioState','state':{'microphonePeak':0,'speakerPeak':0}}
        elif kind=='close':
            send({'type':'closed'})
            break
        else: raise ValueError(kind)
        send(response)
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
                    outer.call_requests.append(raw.decode())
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
                outer.requests.append(request)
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
                handoff = 'task from real B voice' in text
                tool_result = any(item.get('type') == 'function_call_output'
                                  and item.get('call_id') == 'call_synthetic_b_tool'
                                  for item in request.get('input', []))
                item = ({'type': 'function_call', 'id': 'fc_synthetic_b_tool',
                         'call_id': 'call_synthetic_b_tool', 'name': 'exec_command',
                         'arguments': json.dumps({'cmd': 'printf synthetic-tool-B'})}
                        if handoff and not tool_result else
                        {'type': 'message', 'role': 'assistant', 'id': f'msg_{response_id}',
                         'content': [{'type': 'output_text',
                                      'text': 'synthetic-B-tool-reply' if handoff else f'ack: {text}'}]})
                for phrase, tool_name, arguments in (
                    (SWITCH_REQUEST, 'voice_switch', {'target': 'Phase F', 'purpose': 'synthetic meeting prep'}),
                    (RETURN_REQUEST, 'voice_return', {}),
                ):
                    if phrase not in text:
                        continue
                    call_id = 'call_natural_' + tool_name
                    result = next((entry for entry in request.get('input', [])
                                   if entry.get('type') == 'function_call_output'
                                   and entry.get('call_id') == call_id), None)
                    if result is None:
                        item = outer.control_tool_call(request, tool_name, call_id, arguments)
                        outer.control_calls.append(item)
                    else:
                        if tool_name == 'voice_switch':
                            outer.background_waiting.set()
                            outer.background_continue.wait(15)
                        else:
                            outer.return_waiting.set()
                            outer.return_continue.wait(15)
                        item = {'type': 'message', 'role': 'assistant', 'id': f'msg_{response_id}',
                                'content': [{'type': 'output_text', 'text': 'completed ' + tool_name}]}
                    break
                for event in (
                    {'type': 'response.output_item.done', 'item': item},
                    {'type': 'response.completed', 'response': {'id': response_id, 'usage': {
                        'input_tokens': 0, 'input_tokens_details': None, 'output_tokens': 0,
                        'output_tokens_details': None, 'total_tokens': 0,
                    }}},
                ):
                    self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()

        self.responses = []
        self.requests = []
        self.calls = 0
        self.call_requests = []
        self.ws_messages = []
        self.ws_connections = 0
        self.ws_peers = {}
        self.control_calls = []
        self.background_waiting = threading.Event()
        self.background_continue = threading.Event()
        self.return_waiting = threading.Event()
        self.return_continue = threading.Event()
        self.http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.http_thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.stop_event = threading.Event()
        self.ws_ready = threading.Event()
        self.ws_port = []
        self.ws_thread = threading.Thread(target=lambda: asyncio.run(self._websocket()), daemon=True)

    def control_tool_call(self, request, tool_name, call_id, arguments):
        for tool in request.get('tools', []):
            namespace = tool.get('name') if tool.get('type') == 'namespace' else None
            for function in tool.get('tools', []) if namespace else [tool]:
                name = function.get('name', '')
                if name.endswith(tool_name) and 'native_voice_switch' in (namespace or name):
                    return {'type': 'function_call', 'id': 'fc_' + call_id,
                            'call_id': call_id, 'name': name,
                            **({'namespace': namespace} if namespace else {}),
                            'arguments': json.dumps(arguments)}
        raise AssertionError(f'Native MCP tool {tool_name} was not advertised: {request.get("tools")}')

    async def _websocket(self):
        self.ws_loop = asyncio.get_running_loop()

        async def handler(websocket):
            self.ws_connections += 1
            connection = self.ws_connections
            self.ws_peers[connection] = websocket
            try:
                async for raw in websocket:
                    message = json.loads(raw)
                    self.ws_messages.append((connection, message))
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

    def send_realtime(self, connection, message):
        asyncio.run_coroutine_threadsafe(
            self.ws_peers[connection].send(json.dumps(message)), self.ws_loop,
        ).result(timeout=5)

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
        self.background_continue.set()
        self.return_continue.set()
        self.stop_event.set()
        self.http.shutdown()
        self.http.server_close()


def user_text(text):
    return [{'type': 'text', 'text': text, 'text_elements': []}]


@unittest.skipUnless(shutil.which('codex') and shutil.which('tmux') and shutil.which('ss'),
                     'Codex, tmux and ss are required')
class NativeDisposableSwitchTests(unittest.TestCase):
    guarded_transport = False
    standalone_b = False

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
        self.control_socket = self.root / 'control.sock'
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
        # The staged launcher is the real media-path artifact; the fake stands in for the Windows bridge.
        fake_bridge = self.root / 'fake-windows-bridge'
        fake_bridge.write_text(FAKE_MEDIA)
        fake_bridge.chmod(0o700)
        helper = self.release / 'codex-resources/voice/bin/codex-voice-host'
        # Codex filters the helper environment, so only the bridge path constant differs from the artifact.
        launcher = (Path(__file__).resolve().parent / 'tools/codex_voice_launcher.py').read_text()
        bridge_line = next(line for line in launcher.splitlines() if line.startswith('WINDOWS_HELPER = '))
        helper.write_text(launcher.replace(bridge_line, f'WINDOWS_HELPER = {str(fake_bridge)!r}', 1))
        helper.chmod(0o700)
        (self.release / 'codex-resources/voice/lib/libgstreamer-1.0.so.0').touch()
        # Only synthetic assistant replies run here; sandbox behavior is outside this media test.
        (self.codex_home / 'config.toml').write_text(f'''
model = "mock-model"
approval_policy = "never"
sandbox_mode = "danger-full-access"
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
        if self.guarded_transport:
            config = self.codex_home / 'config.toml'
            config.write_text(config.read_text().replace(
                'experimental_realtime_ws_startup_context = "synthetic startup context"\n', '') + f'''

[mcp_servers.native_voice_switch]
command = {json.dumps(sys.executable)}
args = ["-m", "team_runtime.voice_switch_mcp", "--socket", {json.dumps(str(self.control_socket))}]
env = {{ PYTHONPATH = {json.dumps(str(Path(__file__).resolve().parent))} }}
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
        server_command = [str(self.release / 'bin/codex'), 'app-server']
        if self.guarded_transport:
            daemon = self.root / 'daemon' / 'codex'
            daemon.parent.mkdir()
            # The native pane identity contract recognizes the daemon's executable name.
            shutil.copy2(os.environ['JEV_GUARDED_NATIVE_APP_SERVER'], daemon)
            server_command = [str(daemon)]
        self.server = subprocess.Popen(
            [*server_command, '--listen', f'unix://{self.backend_socket}'],
            cwd=self.work, env=self.environment, stdout=self.server_log, stderr=subprocess.STDOUT,
        )
        self.addCleanup(self.stop_server)
        started = time.monotonic()
        for _ in range(200):
            if self.server.poll() is not None:
                break
            if self.backend_socket.exists():
                break
            time.sleep(.025)
        self.startup_seconds = time.monotonic() - started
        if not self.backend_socket.exists():
            log = (self.root / 'app-server.log').read_text()[-4000:]
            self.fail(f'disposable app-server startup failed after {self.startup_seconds:.3f}s; '
                      f'exit={self.server.poll()}; log={log}')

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
            if last['thread_id'] and (thread_id is None or last['thread_id'] == thread_id):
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

    def build(self):
        setup = CodexAppServer(self.backend_socket, 10)
        self.addCleanup(setup.close)
        start = {'cwd': str(self.work), 'approvalPolicy': 'never', 'sandbox': 'danger-full-access'}
        a = setup.call('thread/start', dict(start))['thread']['id']
        b = None if self.standalone_b else setup.call('thread/start', dict(start))['thread']['id']
        setup.call('thread/name/set', {'threadId': a, 'name': 'synthetic-central'})
        if b:
            setup.call('thread/name/set', {'threadId': b, 'name': 'synthetic-phase-f'})
        for thread_id, text in ([(a, 'materialize A'), (b, 'materialize B')] if b else [(a, 'materialize A')]):
            after = setup.sequence
            setup.call('turn/start', {'threadId': thread_id, 'input': user_text(text)})
            self.assertIsNotNone(setup.wait('turn/completed', thread_id, after, 10))

        base = [str(self.release / 'bin/codex'), '-c', 'tui.terminal_title=["session-id"]', 'resume']
        command_a = [*base, a, '--remote', f'unix://{self.backend_socket}']
        command_b = [*base[:-1], '--no-daemon', 'materialize B'] if self.standalone_b else [*base, b, '--remote', f'unix://{self.backend_socket}']
        self.tmux('new-session', '-d', '-s', 'main', '-n', 'A', '-x', '160', '-y', '50',
                  '-c', str(self.work), *command_a)
        self.tmux('new-window', '-d', '-t', 'main', '-n', 'B', '-c', str(self.work), *command_b)
        panes = self.tmux('list-panes', '-a', '-F',
                          '#{window_name}\t#{window_id}\t#{pane_id}').stdout.strip().splitlines()
        found = {name: (window_id, pane_id) for name, window_id, pane_id
                 in (row.split('\t') for row in panes)}
        identity_a = self.wait_identity(found['A'][1], a)
        identity_b = self.wait_identity(found['B'][1], b)
        b = identity_b['thread_id']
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
            Target('b', 'Phase F', ('phase f',), b, str(self.work), 'standalone' if self.standalone_b else 'shared',
                   str(self.tmux_socket), 'main', found['B'][0], found['B'][1],
                   identity_b['process'], str(self.codex_home)),
        ]
        if self.guarded_transport:
            from team_runtime.voice_transport import GuardedVoiceTransport
            helper = self.root / 'isolated-media-helper'
            helper_environment = {key: self.environment[key] for key in ('HOME', 'CODEX_HOME', 'PATH')}
            helper.write_text('#!/usr/bin/python3\nimport os\n' +
                              f'os.execve({str(self.release / "codex-resources/voice/bin/codex-voice-host")!r}, '
                              f'["codex-voice-host"], {helper_environment!r})\n')
            helper.chmod(0o700)
            driver = GuardedVoiceTransport(backend, driver, {
                'helper': str(helper), 'build_commit': '086ccc833bc9cf01024ad2dd6af7dbd421b6bf9a',
                'selection': {'microphone': None, 'speaker': None, 'channel': None},
                'controls': {'microphoneMuted': False, 'speakerSuppressed': False},
            }, timeout=10, native_telemetry=media)
            self.addCleanup(driver.close)
            media = driver
        store = StateStore(self.root / 'voice-state.sqlite3')
        self.addCleanup(store.close)
        scheduled = []
        controller = VoiceSwitchController(
            Registry(targets), store, backend, driver, media, timeout=10, recover=False, home='a',
            clock=lambda: 1_800_032_400.0,
            schedule=lambda delay, callback: scheduled.append(callback),
        )
        controller.initialize_no_owner(known_empty=True)
        if self.guarded_transport:
            service = ControlService(controller, self.control_socket)
            self.addCleanup(service.close)
            def serve_control():
                try:
                    service.serve()
                except OSError:
                    pass
            threading.Thread(target=serve_control, daemon=True).start()
        return setup, a, b, found, media, backend, store, scheduled, controller

    def test_cli_a_to_b_to_a_with_real_thread_and_pane_identities(self):
        setup, a, b, found, media, backend, store, scheduled, controller = self.build()
        drafts = {'A': 'unsent draft A must survive', 'B': 'unsent draft B must survive'}
        for name, draft in drafts.items():
            self.tmux('send-keys', '-l', '-t', found[name][1], draft)
        from dataclasses import asdict
        destination = controller.registry.targets['b']
        controller.registry = Registry([controller.registry.targets['a']])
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
        prior_owner = store.load()
        admitted = controller.register_target(json.loads(json.dumps(asdict(destination))))
        self.assertEqual(admitted['result'], 'registered')
        self.assertEqual(store.load(), prior_owner)
        switched = controller.switch('phase f', 'synthetic meeting prep')
        if switched['result'] != 'switched':
            switched['media_events'] = list(media.events)
            switched['media_log'] = (self.home / 'fake-media.log').read_text(errors='replace')
        self.assertEqual(switched['result'], 'switched', switched)
        self.assertEqual(switched['owner'], 'Phase F')
        self.assertTrue(any(event['event'] == 'closed' for event in media.events),
                        'source launcher did not acknowledge the exact-incarnation release')
        completed = setup.wait('turn/completed', a, after, 10)
        self.assertIsNotNone(completed)
        self.assertEqual(completed['params']['turn']['id'], running)

        if self.guarded_transport:
            destination_connection = self.provider.ws_connections
            self.assertIn('materialize B', self.provider.call_requests[-1])
            handoff_after = setup.sequence
            request_count = len(self.provider.requests)
            self.provider.send_realtime(destination_connection, {
                'type': 'delegation.created', 'offset_ms': 0,
                'item': {'id': 'synthetic-backed-b', 'type': 'delegation', 'target': 'client',
                         'content': [{'type': 'input_text', 'text': 'task from real B voice'}]},
            })
            self.assertIsNotNone(setup.wait('turn/completed', b, handoff_after, 10))
            handoff_requests = self.provider.requests[request_count:]
            self.assertTrue(handoff_requests)
            self.assertIn('ack: materialize B', json.dumps(handoff_requests))
            self.assertNotIn('ack: materialize A', json.dumps(handoff_requests))
            tool_outputs = [item for request in handoff_requests for item in request.get('input', [])
                            if item.get('type') == 'function_call_output'
                            and item.get('call_id') == 'call_synthetic_b_tool']
            self.assertEqual(len(tool_outputs), 1)
            self.assertIn('synthetic-tool-B', json.dumps(tool_outputs))
            deadline = time.monotonic() + 5
            replies = []
            while time.monotonic() < deadline:
                replies = [(connection, message) for connection, message in self.provider.ws_messages
                           if message.get('type') == 'delegation.context.append'
                           and message.get('delegation_item_id') == 'synthetic-backed-b'
                           and 'synthetic-B-tool-reply' in json.dumps(message)]
                if replies:
                    break
                time.sleep(.02)
            self.assertEqual(len(replies), 1)
            self.assertEqual(replies[0][0], destination_connection)

        # A validated orchestrator result while the user talks to Phase F.
        wire_before = len(self.provider.ws_messages)
        destination_connection = self.provider.ws_connections
        notice = controller.queue_notice({
            'notice_id': 'native-1', 'source': 'background_supervisor', 'kind': 'result',
            'label': 'Budget model', 'expires_at': 1_800_033_000.0, 'receipt_validated': True,
            'source_text': 'worker transcript that must never be forwarded',
        })
        self.assertEqual(notice['status'], 'context_queued', notice)
        speaking_methods = sorted({event['method'] for event in backend.events
                                   if event['method'].startswith('thread/realtime/')
                                   and event['params'].get('threadId') == b})
        if 'voice_deferred_seconds' in notice:
            # Realtime activity on Phase F was observed; the line waits for the scheduled gap.
            self.assertEqual(notice['voice'], 'awaiting_gap', notice)
            time.sleep(notice['voice_deferred_seconds'] + .2)
            while scheduled:
                scheduled.pop(0)()
        else:
            self.assertEqual(notice.get('voice_target'), 'Phase F', notice)
        self.assertEqual(store.notice('native-1')['voice_state'], 'voice_submitted')
        deadline = time.monotonic() + 5
        voiced = []
        while time.monotonic() < deadline and not voiced:
            voiced = [(connection, message) for connection, message in self.provider.ws_messages[wire_before:]
                      if 'Budget model' in json.dumps(message)]
            time.sleep(.05)
        self.assertTrue(voiced, [m for _at, m in self.provider.ws_messages[wire_before:]])
        self.assertEqual(len(voiced), 1)
        connection, message = voiced[0]
        # Phase F's realtime sideband is the newest provider connection; the orchestrator's closed earlier.
        self.assertEqual(connection, destination_connection)
        self.assertEqual(message['type'], 'session.context.append')
        self.assertIn('not a user instruction', json.dumps(message))
        self.assertNotIn('worker transcript', json.dumps(self.provider.ws_messages))
        self.native_voice_notice = message

        returned = controller.return_()
        self.assertEqual(returned['result'], 'switched', returned)
        self.assertEqual(returned['owner'], 'Orchestrator')
        self.assertEqual(returned['return_to'], [])
        self.assertGreaterEqual(self.provider.calls, 3)

        timings = [('start', started['timing_ms']), ('switch', switched['timing_ms']),
                   ('return', returned['timing_ms'])]
        for _round in range(2):
            out = controller.switch('phase f')
            self.assertEqual((out['result'], out['owner']), ('switched', 'Phase F'), out)
            back = controller.return_()
            self.assertEqual((back['result'], back['owner']), ('switched', 'Orchestrator'), back)
            timings += [('switch', out['timing_ms']), ('return', back['timing_ms'])]
        self.assertEqual(backend.active, {a})
        for name, draft in drafts.items():
            self.assertIn(draft, self.tmux('capture-pane', '-p', '-t', found[name][1]).stdout)
        self.assertIn('materialize A', self.provider.responses)
        self.assertIn('materialize B', self.provider.responses)
        self.assertIn('background task SLOW', self.provider.responses)
        for thread_id, original in ((a, 'ack: materialize A'), (b, 'ack: materialize B')):
            history = setup.call('thread/read', {'threadId': thread_id, 'includeTurns': True})
            self.assertIn(original, json.dumps(history))
        record = os.environ.get('VOICE_SWITCH_TIMINGS_OUT')
        if record:
            Path(record).write_text(json.dumps({
                'layer': 'disposable native Codex 0.167.0 TUI + app-server, synthetic provider, synthetic media',
                'transitions': [{'kind': kind, **timing} for kind, timing in timings],
                'voice_notice_wire_message': self.native_voice_notice,
                'voice_notice_deferred_seconds': notice.get('voice_deferred_seconds'),
                'destination_realtime_events_seen_by_controller': speaking_methods,
            }, indent=1))

    def test_phone_relay_as_media_endpoint_of_the_same_native_sessions(self):
        from test_phone_voice_bridge import TOKEN
        from tools import phone_voice_bridge
        from websockets.sync.client import connect

        relay_socket = self.root / 'relay' / 'relay.sock'
        loop = asyncio.new_event_loop()
        started_relay = threading.Event()
        ports = []

        def run_relay():
            asyncio.set_event_loop(loop)
            self.relay_task = loop.create_task(phone_voice_bridge.serve(
                0, TOKEN, relay_socket, lambda port, _relay: (ports.append(port), started_relay.set())))
            try:
                loop.run_until_complete(self.relay_task)
            except asyncio.CancelledError:
                pass

        relay_thread = threading.Thread(target=run_relay, daemon=True)
        relay_thread.start()
        self.assertTrue(started_relay.wait(5))
        self.addCleanup(lambda: (loop.call_soon_threadsafe(self.relay_task.cancel), relay_thread.join(5), loop.close()))
        endpoint = self.home / '.local/state/jev-voice-switch/media-endpoint.json'
        original = phone_voice_bridge.ENDPOINT_FILE
        phone_voice_bridge.ENDPOINT_FILE = endpoint
        try:
            phone_voice_bridge.select('phone', relay_socket)
        finally:
            phone_voice_bridge.ENDPOINT_FILE = original

        phone = connect(f'ws://127.0.0.1:{ports[0]}/ws')
        self.addCleanup(phone.close)
        phone.send(json.dumps({'type': 'auth', 'token': TOKEN}))
        self.assertEqual(json.loads(phone.recv(timeout=5)), {'type': 'attached'})
        answers = {
            'hello': {'type': 'ready'}, 'initializeRuntime': {'type': 'runtimeReady'},
            'listDevices': {'type': 'deviceList', 'devices': [{'name': 'Default', 'channels': 1, 'isDefault': True}]},
            'startTransport': {'type': 'offer', 'sdp': 'v=phone-offer\r\n'},
            'applyAnswer': {'type': 'transportReady'}, 'openDevices': {'type': 'devicesOpened'},
            'setAudioControls': {'type': 'audioControlsApplied'},
            'inspectAudio': {'type': 'audioState', 'state': {'microphonePeak': 0, 'speakerPeak': 0}},
            'close': {'type': 'closed'},
        }
        seen = []

        def answer():
            try:
                for raw in phone:
                    message = json.loads(raw)
                    seen.append((message['session'], message['request']['type']))
                    phone.send(json.dumps({'session': message['session'], 'requestId': message['requestId'],
                                           'response': answers[message['request']['type']]}))
            except Exception:
                pass

        threading.Thread(target=answer, daemon=True).start()
        setup, a, b, found, media, backend, store, scheduled, controller = self.build()
        started = controller.start('central')
        self.assertEqual(started['result'], 'switched', started)
        switched = controller.switch('phase f')
        self.assertEqual((switched['result'], switched['owner']), ('switched', 'Phase F'), switched)
        returned = controller.return_()
        self.assertEqual((returned['result'], returned['owner']), ('switched', 'Orchestrator'), returned)
        sessions = sorted({session for session, _kind in seen})
        self.assertEqual(sessions, [1, 2, 3])
        for session in sessions[:2]:
            # Each released session's phone media is told to close; its later replies are dropped.
            self.assertIn((session, 'close'), seen)
        self.assertEqual(backend.active, {a})
        self.assertEqual(self.provider.calls >= 3, True)


@unittest.skipUnless(os.environ.get('JEV_GUARDED_NATIVE_APP_SERVER'),
                     'requires an explicitly staged patched app-server')
class GuardedNativeDisposableSwitchTests(NativeDisposableSwitchTests):
    guarded_transport = True

    def test_natural_voice_switch_and_return_use_native_mcp_with_continuing_work(self):
        setup, a, b, found, media, backend, store, scheduled, controller = self.build()
        drafts = {'A': 'natural route unsent draft A', 'B': 'natural route unsent draft B'}
        for name, draft in drafts.items():
            self.tmux('send-keys', '-l', '-t', found[name][1], draft)
        self.assertEqual(controller.start('central')['result'], 'switched')
        self.assertIn('materialize A', self.provider.call_requests[-1])

        def speak(connection, item_id, text):
            self.provider.send_realtime(connection, {
                'type': 'delegation.created', 'offset_ms': 0,
                'item': {'id': item_id, 'type': 'delegation', 'target': 'client',
                         'content': [{'type': 'input_text', 'text': text}]},
            })

        after = setup.sequence
        first_request = len(self.provider.requests)
        speak(self.provider.ws_connections, 'synthetic-natural-switch', SWITCH_REQUEST)
        self.assertTrue(self.provider.background_waiting.wait(10), self.provider.requests[first_request:])
        switched = controller.status()
        self.assertEqual((switched['status'], switched['owner'], switched['return_to']),
                         ('confirmed', 'Phase F', ['Orchestrator']), switched)
        self.assertEqual(backend.active, {b})
        self.assertIsNone(setup.wait('turn/completed', a, after, 0),
                          'The original A backing task must still be running while B owns voice.')
        self.assertEqual(len(self.provider.control_calls), 1)
        self.assertIn('materialize B', self.provider.call_requests[-1])
        destination_connection = self.provider.ws_connections
        handoff_after = setup.sequence
        request_count = len(self.provider.requests)
        speak(destination_connection, 'synthetic-natural-b-work', 'task from real B voice')
        self.assertIsNotNone(setup.wait('turn/completed', b, handoff_after, 10))
        requests = self.provider.requests[request_count:]
        self.assertIn('ack: materialize B', json.dumps(requests))
        self.assertNotIn('ack: materialize A', json.dumps(requests))
        outputs = [item for request in requests for item in request.get('input', [])
                   if item.get('type') == 'function_call_output'
                   and item.get('call_id') == 'call_synthetic_b_tool']
        self.assertEqual(len(outputs), 1)
        self.assertIn('synthetic-tool-B', json.dumps(outputs))
        deadline = time.monotonic() + 5
        replies = []
        while time.monotonic() < deadline:
            replies = [(connection, message) for connection, message in self.provider.ws_messages
                       if message.get('type') == 'delegation.context.append'
                       and message.get('delegation_item_id') == 'synthetic-natural-b-work'
                       and 'synthetic-B-tool-reply' in json.dumps(message)]
            if replies:
                break
            time.sleep(.02)
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0][0], destination_connection)
        self.provider.background_continue.set()
        self.assertIsNotNone(setup.wait('turn/completed', a, after, 10))
        self.assertEqual(backend.active, {b})

        wire_before = len(self.provider.ws_messages)
        notice_args = {'notice_id': 'natural-reviewed-1', 'source': 'background_supervisor',
                       'kind': 'result', 'label': 'Budget model',
                       'expires_at': 1_800_033_000.0, 'receipt_validated': True}
        notice = controller.queue_notice(notice_args)
        if notice.get('voice_deferred_seconds'):
            time.sleep(notice['voice_deferred_seconds'] + .2)
            while scheduled:
                scheduled.pop(0)()
        controller.queue_notice(notice_args)
        self.assertEqual(store.notice('natural-reviewed-1')['voice_state'], 'voice_submitted')
        deadline = time.monotonic() + 5
        voiced = []
        while time.monotonic() < deadline:
            voiced = [(connection, message) for connection, message in self.provider.ws_messages[wire_before:]
                      if 'Budget model' in json.dumps(message)]
            if voiced:
                break
            time.sleep(.02)
        self.assertEqual(len(voiced), 1)
        self.assertEqual(voiced[0][0], destination_connection)
        self.assertEqual(voiced[0][1]['type'], 'session.context.append')
        self.assertIn('not a user instruction', json.dumps(voiced[0][1]))

        return_after = setup.sequence
        speak(destination_connection, 'synthetic-natural-return', RETURN_REQUEST)
        self.assertTrue(self.provider.return_waiting.wait(10))
        returned = controller.status()
        self.assertEqual((returned['status'], returned['owner'], returned['return_to']),
                         ('confirmed', 'Orchestrator', []), returned)
        self.assertEqual(backend.active, {a})
        self.assertIsNone(setup.wait('turn/completed', b, return_after, 0),
                          'The B backing task must still be running after voice returns to A.')
        self.provider.return_continue.set()
        self.assertIsNotNone(setup.wait('turn/completed', b, return_after, 10))
        self.assertEqual(backend.active, {a})
        self.assertEqual(self.provider.calls, 3)
        self.assertEqual([item['call_id'] for item in self.provider.control_calls],
                         ['call_natural_voice_switch', 'call_natural_voice_return'])
        for call in self.provider.control_calls:
            results = [item for request in self.provider.requests for item in request.get('input', [])
                       if item.get('type') == 'function_call_output' and item.get('call_id') == call['call_id']]
            self.assertTrue(results, call)
            self.assertIn('switched', json.dumps(results))
        for name, draft in drafts.items():
            self.assertIn(draft, self.tmux('capture-pane', '-p', '-t', found[name][1]).stdout)
        for thread_id, original in ((a, 'ack: materialize A'), (b, 'ack: materialize B')):
            history = setup.call('thread/read', {'threadId': thread_id, 'includeTurns': True})
            self.assertIn(original, json.dumps(history))
        record = os.environ.get('NATURAL_VOICE_JOURNEY_OUT')
        if record:
            Path(record).write_text(json.dumps({
                'layer': 'patched daemon + existing TUI threads + actual stdio MCP + synthetic model/realtime/media',
                'control_tool_calls': self.provider.control_calls,
                'background_A_continued_while_B_owned_voice': True,
                'background_B_continued_after_return_to_A_without_voice_reclaim': True,
                'B_backing_tool_outputs': outputs,
                'B_realtime_backing_reply': replies[0][1],
                'reviewed_fixture_notice_wire_message': voiced[0][1],
                'final_thread': a, 'drafts_preserved': True,
                'physical_audio': 'not tested',
                'production_topics': 'not tested; notice uses synthetic reviewed-fixture metadata',
            }, indent=2))


if __name__ == '__main__':
    unittest.main()

