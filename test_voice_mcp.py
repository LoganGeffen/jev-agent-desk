import base64
import os
from pathlib import Path
import uuid
import re
import shlex
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from codex_actions import tmux
from reply_watch import ReplyWatch
from server import make_server as make_desk
from test_jarvis_tools import DisposableDesk
import voice_mcp

AUD = 'test-aud-tag'
EMAIL = 'logan@example.test'


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


class Signer:
    def __init__(self, kid):
        self.kid = kid
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def jwk(self):
        numbers = self.key.public_key().public_numbers()
        return {'kid': self.kid, 'kty': 'RSA', 'alg': 'RS256', 'use': 'sig',
                'e': b64(numbers.e.to_bytes(3, 'big')), 'n': b64(numbers.n.to_bytes(256, 'big'))}

    def token(self, issuer, **claims):
        payload = {'iss': issuer, 'aud': [AUD], 'email': EMAIL, 'exp': time.time() + 600, 'iat': time.time(), 'type': 'app'}
        payload.update(claims)
        head = b64(json.dumps({'alg': 'RS256', 'kid': self.kid, 'typ': 'JWT'}).encode())
        body = b64(json.dumps(payload).encode())
        signature = self.key.sign(f'{head}.{body}'.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f'{head}.{body}.{b64(signature)}'


class VoiceMCPBase(DisposableDesk):
    def setUp(self):
        super().setUp()
        self.app.reply_watch = ReplyWatch()  # the shared fixture stubs reply observation; this suite needs the real one
        self.signer, self.stranger = Signer('k1'), Signer('k2')
        certs = {'keys': [self.signer.jwk()]}
        self.cert_fetches = 0
        test = self

        class Certs(BaseHTTPRequestHandler):
            def do_GET(self):
                test.cert_fetches += 1
                data = json.dumps(certs).encode() if self.path == '/cdn-cgi/access/certs' else b'{}'
                self.send_response(200)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        self.certs = ThreadingHTTPServer(('127.0.0.1', 0), Certs)
        threading.Thread(target=self.certs.serve_forever, daemon=True).start()
        self.addCleanup(self.certs.server_close)
        self.addCleanup(self.certs.shutdown)
        self.issuer = f'http://127.0.0.1:{self.certs.server_port}'

        self.desk = make_desk(self.app)
        threading.Thread(target=self.desk.serve_forever, daemon=True).start()
        self.addCleanup(self.desk.server_close)
        self.addCleanup(self.desk.shutdown)

        self.run_root = self.root / 'run'
        (self.run_root / 'working-memory').mkdir(parents=True)
        (self.run_root / 'orchestrator').mkdir()
        (self.run_root / 'working-memory' / 'work-brief.json').write_text(json.dumps(
            {'updated_at': 1795104740, 'facts': [{'text': 'Fri Nov 20: Kyla asked to meet; no time set.'}, {'text': 'Twist training dates proposed.'}]}))
        (self.run_root / 'orchestrator' / 'open-threads.md').write_text('# Open\n- George: await his reply.\n')
        self.command_config = self.root / 'command.json'
        self.command_config.write_text(json.dumps({'agent_orchestrator': {'provider': 'claude', 'identity': self.targets['Controller']['identity']}}))
        self.rules = self.root / 'orchestrator.md'
        self.rules.write_text('- Test rule: never promise callbacks.\n')
        self.log = self.root / 'voice-log.jsonl'
        connector = voice_mcp.VoiceConnector(voice_mcp.Desk(f'http://127.0.0.1:{self.desk.server_port}'), self.run_root,
                                             self.command_config, self.log, self.rules, ask_wait=10, poll=0.2, turn_log=None)
        verifier = voice_mcp.AccessVerifier(self.issuer, AUD, [EMAIL])
        self.mcp = voice_mcp.make_server(connector, verifier, allowed_hosts=['voice.example.test'])
        threading.Thread(target=self.mcp.serve_forever, daemon=True).start()
        self.addCleanup(self.mcp.server_close)
        self.addCleanup(self.mcp.shutdown)

        self.replies = {}
        def history(agent):
            turns = [{'id': 'reply-' + agent['thread_id'], 'status': 'completed', 'items': []}]
            for text, answer in list(self.replies.items()):
                for label, target in self.targets.items():
                    if target['pane'] == agent['pane_id'] and text.replace('\n', '\r').encode() in self.received(label):
                        turns.append({'id': 'turn-' + str(abs(hash(text))), 'status': 'completed', 'items': [
                            {'type': 'userMessage', 'content': [{'type': 'text', 'text': text}]},
                            {'type': 'agentMessage', 'phase': 'final_answer', 'text': answer}]})
            return {'turns': turns}
        mocked = patch('reply_watch.history', side_effect=history)
        mocked.start()
        self.addCleanup(mocked.stop)

    def received(self, name):
        path = self.root / (name.replace(' ', '-') + '.input')
        return path.read_bytes() if path.exists() else b''

    def post(self, body, token=None, host='voice.example.test', method='POST', port=None, session=None, with_headers=False):
        headers = {'Host': host, 'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'}
        if session:
            headers['Mcp-Session-Id'] = session
        if token is not False:
            headers['Cf-Access-Jwt-Assertion'] = token or self.signer.token(self.issuer)
        data = json.dumps(body).encode() if method == 'POST' else None
        request = Request(f'http://127.0.0.1:{port or self.mcp.server_port}/', data=data, headers=headers, method=method)
        try:
            with build_opener(ProxyHandler({})).open(request, timeout=90) as response:
                raw = response.read()
                if with_headers:
                    return response.status, json.loads(raw) if raw else None, response.headers
                return response.status, json.loads(raw) if raw else None
        except HTTPError as error:
            return error.code, json.loads(error.read() or b'null')

    def call(self, name, arguments=None):
        status, body = self.post({'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call',
                                  'params': {'name': name, 'arguments': arguments or {}}})
        self.assertEqual(status, 200, body)
        return body['result']

    def initialize(self):
        status, body = self.post({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'claude-ai', 'version': '0'}}})
        self.assertEqual(status, 200, body)
        return body['result']


class VoiceMCPEndToEnd(VoiceMCPBase):
    def test_every_request_needs_a_valid_access_identity(self):
        ping = {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}
        self.assertEqual(self.post(ping)[0], 200)
        cases = {
            'missing': False,
            'other key': self.stranger.token(self.issuer),
            'other app': self.signer.token(self.issuer, aud=['someone-else']),
            'other issuer': self.signer.token('https://evil.cloudflareaccess.com'),
            'expired': self.signer.token(self.issuer, exp=time.time() - 600),
            'other person': self.signer.token(self.issuer, email='mallory@example.test'),
            'garbage': 'a.b.c',
        }
        for label, token in cases.items():
            with self.subTest(label):
                status, body = self.post(ping, token=token)
                self.assertEqual(status, 401, body)
        self.assertEqual(self.post(ping, host='127.0.0.1')[0], 403)
        self.assertEqual(self.post(None, method='GET')[0], 405)
        self.assertEqual(self.received('Dog Data') + self.received('Controller') + self.received('Notes'), b'')
        self.assertLessEqual(self.cert_fetches, 3)

    def test_handshake_lists_tools_and_rules_reach_the_first_reply_once(self):
        result = self.initialize()
        self.assertEqual(result['protocolVersion'], '2025-06-18')
        self.assertIn('Test rule: never promise callbacks.', result['instructions'])
        self.assertEqual(self.post({'jsonrpc': '2.0', 'method': 'notifications/initialized'})[0], 202)
        status, body = self.post({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
        self.assertEqual(status, 200)
        self.assertLessEqual({'timeline', 'open', 'touched', 'send'}, {t['name'] for t in body['result']['tools']})
        first = self.call('list_sessions')
        self.assertFalse(first['isError'], first)
        self.assertEqual(len(first['content']), 2)
        self.assertIn('Test rule', first['content'][1]['text'])
        for name in ('Dog Data', 'Controller', 'Notes'):
            self.assertIn(name, first['content'][0]['text'])
        second = self.call('list_sessions')
        self.assertEqual(len(second['content']), 1)
        self.initialize()
        self.assertEqual(len(self.call('list_sessions')['content']), 2)

    def test_orient_combines_time_live_sessions_briefs_and_threads(self):
        text = self.call('orient')['content'][0]['text']
        self.assertIn('Now: ', text)
        self.assertIn('Live sessions: ', text)
        self.assertIn('Dog Data', text)
        self.assertNotIn('Kyla asked to meet', text)
        self.assertIn('skipped as stale', text)
        self.assertIn('George: await his reply', text)
        self.assertNotIn('Personal brief', text)

    def test_send_delivers_exact_text_only_to_the_named_session(self):
        text = 'Rerun the QC step, then tell me which samples failed. Café ✓'
        result = self.call('send_to_session', {'session': 'dog data', 'text': text})
        self.assertFalse(result['isError'], result)
        self.assertTrue(result['content'][0]['text'].startswith('Sent to Dog Data.'), result)
        self.assertIn(text.encode(), self.received('Dog Data'))
        self.assertEqual(self.received('Controller') + self.received('Notes'), b'')
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        sends = [r for r in records if r['kind'] == 'send_to_session']
        self.assertEqual([r['phase'] for r in sends], ['attempt', 'result'])
        self.assertEqual(sends[0]['text'], text)
        self.assertEqual(sends[1]['outcome'], 'sent')

    def test_unknown_or_ambiguous_session_sends_nothing(self):
        unknown = self.call('send_to_session', {'session': 'B-locus', 'text': 'hello'})
        self.assertTrue(unknown['isError'])
        self.assertIn('No session matches', unknown['content'][0]['text'])
        self.app.rename_tab(self.targets['Notes']['tab'], 'Data Notes')
        ambiguous = self.call('send_to_session', {'session': 'data', 'text': 'hello'})
        self.assertTrue(ambiguous['isError'])
        self.assertIn('more than one session', ambiguous['content'][0]['text'])
        self.assertEqual(self.received('Dog Data') + self.received('Controller') + self.received('Notes'), b'')

    def test_missing_desk_sends_nothing(self):
        self.desk.shutdown()
        self.desk.server_close()
        down = self.call('send_to_session', {'session': 'Notes', 'text': 'hi'})
        self.assertTrue(down['isError'])
        self.assertEqual(self.received('Dog Data') + self.received('Controller') + self.received('Notes'), b'')


class VoiceMCPUnits(__import__('unittest').TestCase):
    def test_spoken_part(self):
        self.assertEqual(voice_mcp.spoken_part('**Spoken:** All idle.\n\nMore.'), 'All idle.')
        self.assertIsNone(voice_mcp.spoken_part('No marker here.'))

    def test_team_domain_must_be_https(self):
        with self.assertRaises(ValueError):
            voice_mcp.AccessVerifier('http://orange.cloudflareaccess.com', AUD)
        with self.assertRaises(ValueError):
            voice_mcp.AccessVerifier('https://orange.cloudflareaccess.com', '')

    def test_desk_must_be_loopback(self):
        with self.assertRaises(ValueError):
            voice_mcp.Desk('http://example.com:54534')


SCREENS = Path(__file__).with_name('test-fixtures') / 'claude-prompts'
SCREEN_FIXTURE = r'''
import ctypes, os, sys, tty
ctypes.CDLL(None).prctl(15, b'codex', 0, 0, 0)
log, screen, root, mode = sys.argv[1:5]
flag = os.path.join(root, 'working' + os.environ['TMUX_PANE'].replace('%', '-'))
tty.setraw(0)
def show(text):
    os.write(1, b'\x1b[H\x1b[2J\x1b[3J' + text.replace('\n', '\r\n').encode())
show(open(screen).read() if screen != '-' else 'ready\n')
MENU = ['Review hooks', 'Trust all and continue', "Continue without trusting (hooks won't run)"]
def menu(chosen):
    show('  Hooks need review\n  4 hooks are new or changed.\n' + ''.join(
        ('› ' if n == chosen else '  ') + f'{n}. {label}\n' for n, label in enumerate(MENU, 1)) + '  enter confirm · esc skip\n')
chosen = 1 if mode in ('menu', 'frozen') else 0
if chosen:
    menu(chosen)
os.write(1, b'\x1b[?2004h')
while True:
    data = os.read(0, 65536)
    with open(log, 'ab') as stream:
        stream.write(data)
    if chosen:
        moves = data.count(b'\x1b[B') + data.count(b'\x1bOB') - data.count(b'\x1b[A') - data.count(b'\x1bOA')
        if moves and mode == 'menu':
            chosen = max(1, min(len(MENU), chosen + moves))
            menu(chosen)
        if b'\r' in data:
            show('Confirmed ' + str(chosen) + '\n\n> \n')
            chosen = 0
    elif mode == 'prompt' and data.isdigit():
        show('Chose ' + data.decode() + '\n\n> \n')
    elif mode in ('prompt', 'work') and data == b'\x1b':
        if os.path.exists(flag):
            os.remove(flag)
        show('Interrupted\n\n> \n')
'''


FAKE_CODEX = r'''
import ctypes, json, os, sys, tty
if os.environ.get('FAKE_CODEX_NAMED') != '1':
    os.environ['FAKE_CODEX_NAMED'] = '1'
    os.execv(sys.executable, ['codex', os.path.abspath(__file__), *sys.argv[1:]])
root = os.environ['FAKE_CODEX_ROOT']
argv = sys.argv[1:]
stuck = 'check_for_update_on_startup=false' not in argv
if stuck:
    open(os.path.join(root, f'nothread-{os.getpid()}'), 'w').close()
else:
    with open(os.path.join(root, 'codex-argv.json'), 'w') as stream:
        json.dump(argv, stream)
ctypes.CDLL(None).prctl(15, b'codex', 0, 0, 0)
tty.setraw(0)
def show(text):
    os.write(1, b'\x1b[H\x1b[2J\x1b[3J' + text.replace('\n', '\r\n').encode())
if stuck:
    show('  Update available 0.169.0 -> 0.171.0\n> 1. Update now\n  2. Skip\n  enter continue · esc skip\n')
else:
    model = argv[argv.index('--model') + 1] if '--model' in argv else '?'
    effort = next((a.split('=', 1)[1].strip('"') for a in argv if a.startswith('model_reasoning_effort=')), '?')
    show('> ' + argv[-1][:60] + '\n\n  ' + model + ' ' + effort + ' · demo\n')
while True:
    data = os.read(0, 65536)
'''


class VoiceMCPSessionControl(VoiceMCPBase):
    """Milestone 2 tools against extra disposable panes that show captured Claude Code screens."""

    def setUp(self):
        super().setUp()
        self.fixture = self.root / 'screen_fixture.py'
        self.fixture.write_text(SCREEN_FIXTURE)
        self.workspaces = self.root / 'projects'
        (self.workspaces / 'demo').mkdir(parents=True)
        test = self

        def identity(pid, **kwargs):
            stat = Path('/proc') / str(pid) / 'stat'
            thread = None if (test.root / f'nothread-{pid}').exists() else str(uuid.UUID(int=int(pid)))
            return {'process': str(pid) + ':' + stat.read_text().split()[21], 'thread_id': thread, 'tracking': 'synthetic'}
        for target in ('server.process_identity', 'codex_actions.process_identity'):
            mocked = patch(target, side_effect=identity)
            mocked.start()
            self.addCleanup(mocked.stop)
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        fake = bin_dir / 'codex'
        fake.write_text('#!' + sys.executable + '\n' + FAKE_CODEX)
        fake.chmod(0o755)
        tmux(self.socket, 'set-option', '-g', 'default-shell', '/bin/bash')
        tmux(self.socket, 'set-environment', '-g', 'FAKE_CODEX_ROOT', str(self.root))
        environment = patch.dict(os.environ, {'PATH': f"{bin_dir}:{os.environ['PATH']}", 'FAKE_CODEX_ROOT': str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)
        probe = self.root / 'which-codex'
        tmux(self.socket, 'new-window', '-d', '-t', 'tabs:', '-n', 'probe', f'command -v codex > {probe}')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (probe.exists() and probe.read_text().strip()):
            time.sleep(0.05)
        self.assertEqual(probe.read_text().strip(), str(fake), 'tests must never reach the real codex binary')
        self.codex_config = self.root / 'codex-config.toml'
        self.codex_config.write_text('model = "gpt-6-astra"\nmodel_reasoning_effort = "medium"\n')
        self.claude_settings = self.root / 'claude-settings.json'
        self.claude_settings.write_text(json.dumps({'model': 'opus[1m]', 'effortLevel': 'high'}))
        controller = tmux(self.socket, 'display-message', '-p', '-t', self.targets['Controller']['pane'], '#{pane_pid}')
        self.orchestrator_thread = str(uuid.UUID(int=int(controller)))
        self.command_config.write_text(json.dumps({'thread_id': 'desk:codex:' + self.orchestrator_thread,
                                                   'agent_orchestrator': {'provider': 'codex', 'identity': '1:2:codex:stale-before-restart'}}))

        def activity(agent, thread=None):
            working = (test.root / ('working' + agent['pane_id'].replace('%', '-'))).exists()
            return {'state': 'working' if working else 'ready', 'turn_id': 'reply-' + str(agent.get('thread_id')),
                    'source': 'synthetic', 'observed_at': None}
        mocked = patch('agent_activity.AgentActivity.read', side_effect=activity)
        mocked.start()
        self.addCleanup(mocked.stop)
        self.app.readback_preparation.activity = activity

        self.turns = {}
        def read_page(provider, thread_id, binding=None, before=None):
            turns = self.turns.get(thread_id, [])
            if before is None:
                return {'turns': turns[-20:], 'nextCursor': 'older' if len(turns) > 20 else None}
            return {'turns': turns[:-20], 'nextCursor': None}
        mocked = patch('server.conversation_page', side_effect=read_page)
        mocked.start()
        self.addCleanup(mocked.stop)

    def connector(self, connector_type=voice_mcp.VoiceConnector):
        connector = connector_type(voice_mcp.Desk(f'http://127.0.0.1:{self.desk.server_port}'), self.run_root,
                                             self.command_config, self.log, self.rules, ask_wait=10, poll=0.2,
                                             workspace_roots=[self.workspaces, self.root],
                                             codex_config=self.codex_config, claude_settings=self.claude_settings,
                                             turn_log=self.root / 'turn-ends.jsonl', confirm_seconds=3,
                                             unread_state=self.root / 'tmux-status.json', settle_seconds=4)
        return connector

    def call(self, name, arguments=None):
        if not hasattr(self, 'control'):
            self.control = voice_mcp.make_server(self.connector(), voice_mcp.AccessVerifier(self.issuer, AUD, [EMAIL]),
                                                 allowed_hosts=['voice.example.test'])
            threading.Thread(target=self.control.serve_forever, daemon=True).start()
            self.addCleanup(self.control.server_close)
            self.addCleanup(self.control.shutdown)
            self.mcp_port = self.control.server_port
        status, body = self.post({'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': {'name': name, 'arguments': arguments or {}}},
                                 port=self.mcp_port, session=getattr(self, 'session', None))
        self.assertEqual(status, 200, body)
        return body['result']

    def new_conversation(self):
        self.call('list_sessions')
        status, body, headers = self.post({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'claude-ai', 'version': '0'}}},
            port=self.mcp_port, with_headers=True)
        self.assertEqual(status, 200, body)
        self.session = headers['Mcp-Session-Id']
        return self.session

    def text(self, name, arguments=None, error=False):
        result = self.call(name, arguments)
        self.assertEqual(result['isError'], error, result)
        return result['content'][0]['text']

    def open_pane(self, name, screen='-', mode='plain', working=False):
        command = 'exec -a codex ' + shlex.join([sys.executable, str(self.fixture), str(self.root / (name + '.input')),
                                                 str(SCREENS / screen) if screen != '-' else '-', str(self.root), mode])
        window, pane = tmux(self.socket, 'new-window', '-d', '-P', '-F', '#{window_id}\t#{pane_id}', '-t', 'tabs:', '-n', name,
                            command).split('\t')
        tmux(self.socket, 'resize-window', '-t', window, '-x', '140', '-y', '45')
        if working:
            (self.root / ('working' + pane.replace('%', '-'))).write_text('1')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = self.app.observe()
            live = next((p for t in state['tabs'] if t['id'] == window for p in t['panes'] if p.get('thread_id')), None)
            if live and (screen == '-' or tmux(self.socket, 'capture-pane', '-p', '-t', pane).strip()):
                return {'tab': window, 'pane': pane, 'identity': live['identity'], 'thread_id': live['thread_id']}
            time.sleep(0.05)
        raise AssertionError('fixture pane did not start')

    def typed(self, name):
        path = self.root / (name + '.input')
        return path.read_bytes() if path.exists() else b''

    def records(self, kind):
        return [json.loads(line) for line in self.log.read_text().splitlines() if json.loads(line)['kind'] == kind]

    def test_tools_list_keeps_the_six_and_adds_the_new_ones(self):
        status, body = self.post({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
        tools = {t['name']: t for t in body['result']['tools']}
        self.assertEqual(set(tools), {'timeline', 'open', 'touched', 'send', 'respond_to_prompt', 'interrupt_session',
                                      'close_session', 'rename_session', 'brain_search', 'loops_list', 'loops_feedback',
                                      'recent_activity', 'search_transcripts', 'read_transcript'})
        for name in ('send', 'respond_to_prompt', 'interrupt_session', 'close_session', 'rename_session', 'loops_feedback'):
            self.assertFalse(tools[name]['annotations']['readOnlyHint'], name)
        for name in ('timeline', 'open', 'touched', 'brain_search', 'loops_list', 'recent_activity', 'search_transcripts',
                     'read_transcript'):
            self.assertTrue(tools[name]['annotations']['readOnlyHint'], name)
        for tool in tools.values():
            self.assertIn('logan_said', tool['inputSchema']['properties'], tool['name'])
        self.assertTrue(tools['close_session']['annotations']['destructiveHint'])

    def test_get_session_reports_prompt_last_message_and_reply_from_the_transcript(self):
        target = self.open_pane('Perm', 'permission.txt', 'prompt')
        long_reply = 'Result line. ' * 400
        self.turns[target['thread_id']] = [
            {'id': 't1', 'status': 'completed', 'items': [
                {'type': 'userMessage', 'content': [{'type': 'text', 'text': 'Create the probe file please.'}]},
                {'type': 'agentMessage', 'text': long_reply}]},
            {'id': 't2', 'status': 'inProgress', 'items': [
                {'type': 'userMessage', 'content': [{'type': 'text', 'text': voice_mcp.VOICE_PREFIX + 'Now touch it.'}]}]}]
        short = self.text('get_session', {'session': 'perm'})
        self.assertIn('Perm is finished, with a reply.', short)
        self.assertIn('It is showing a permission prompt', short)
        self.assertIn('a permission prompt: "Do you want to proceed?"', short)
        self.assertIn('touch probe-file.txt', short)
        self.assertIn('1. Yes; 2. Yes, and always allow', short)
        self.assertIn('4. No.', short)
        self.assertIn('from Logan (by voice):\nNow touch it.', short)
        self.assertIn('Result line.', short)
        self.assertLess(len(short), 2200)
        full = self.text('get_session', {'session': 'perm', 'full': True})
        self.assertGreater(len(full), 4000)
        self.assertLess(len(full), 6500)
        self.assertEqual(self.typed('Perm'), b'')

    def test_respond_to_prompt_sends_only_a_displayed_option(self):
        self.open_pane('Perm', 'permission.txt', 'prompt')
        refused = self.text('respond_to_prompt', {'session': 'perm', 'option': '7'}, error=True)
        self.assertIn('not exactly one of the shown options', refused)
        refused = self.text('respond_to_prompt', {'session': 'perm', 'option': 'yes and'}, error=True)
        self.assertIn('Nothing was sent', refused)
        self.assertEqual(self.typed('Perm'), b'')
        answered = self.text('respond_to_prompt', {'session': 'perm', 'option': 'yes'})
        self.assertIn('Answered Perm\'s prompt with 1. Yes.', answered)
        self.assertEqual(self.typed('Perm'), b'1')
        again = self.text('respond_to_prompt', {'session': 'perm', 'option': '1'}, error=True)
        self.assertIn('not showing a prompt', again)
        self.assertEqual(self.typed('Perm'), b'1')
        self.assertEqual([r['phase'] for r in self.records('respond_to_prompt')], ['attempt', 'result'])
        self.assertEqual(self.typed('Dog Data') + self.typed('Controller') + self.typed('Notes'), b'')

    def test_question_options_match_by_label_and_unclear_outcome_is_uncertain(self):
        self.open_pane('Ask', 'question.txt', 'prompt')
        self.assertIn('2. Blue (cool)', self.text('get_session', {'session': 'ask'}))
        self.assertIn('with 2. Blue (cool)', self.text('respond_to_prompt', {'session': 'ask', 'option': 'blue'}))
        self.assertEqual(self.typed('Ask'), b'2')
        self.open_pane('Stuck', 'question.txt', 'stuck')
        uncertain = self.text('respond_to_prompt', {'session': 'stuck', 'option': '1'})
        self.assertIn('uncertain', uncertain)
        self.assertIn('Not retried', uncertain)
        self.assertEqual(self.typed('Stuck'), b'1')

    def test_enter_confirmed_menus_are_answered_by_moving_the_highlight(self):
        self.open_pane('Hooks', '-', 'menu')
        self.open_pane('Frozen', '-', 'frozen')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and 'Trust all' not in self.text('get_session', {'session': 'frozen'}):
            time.sleep(0.1)
        self.assertIn('2. Trust all and continue', self.text('get_session', {'session': 'hooks'}))
        answered = self.text('respond_to_prompt', {'session': 'hooks', 'option': 'continue without'})
        self.assertIn("Answered Hooks's prompt with 3. Continue without trusting", answered)
        self.assertEqual(self.typed('Hooks').replace(b'\x1bO', b'\x1b['), b'\x1b[B\x1b[B\r')
        refused = self.text('respond_to_prompt', {'session': 'frozen', 'option': '2'})
        self.assertIn('was not answered', refused)
        self.assertIn('Enter was not pressed', refused)
        self.assertNotIn(b'\r', self.typed('Frozen'))

    def test_changed_identity_blocks_prompt_answer(self):
        target = self.open_pane('Perm', 'permission.txt', 'prompt')
        connector = self.connector()
        original = connector.resolve
        calls = []
        def resolve(query):
            row, state = original(query)
            calls.append(1)
            if len(calls) == 2:
                row = {**row, 'identity': row['identity'] + ':replaced'}
            return row, state
        connector.resolve = resolve
        with self.assertRaises(voice_mcp.DeskError):
            connector.respond_to_prompt({'session': 'perm', 'option': '1'})
        self.assertEqual(self.typed('Perm'), b'')

    def test_interrupt_only_a_working_session(self):
        self.open_pane('Idle')
        self.assertIn('not working; nothing was interrupted', self.text('interrupt_session', {'session': 'idle'}))
        self.assertEqual(self.typed('Idle'), b'')
        self.open_pane('Busy', 'working.txt', 'work', working=True)
        self.assertIn('Busy is working.', self.text('get_session', {'session': 'busy'}))
        self.assertIn('Stopped Busy\'s current turn', self.text('interrupt_session', {'session': 'busy'}))
        self.assertEqual(self.typed('Busy'), b'\x1b')
        self.assertEqual([r['outcome'] for r in self.records('interrupt_session') if r['phase'] == 'result'], ['stopped'])

    def test_close_requires_exact_name_and_spares_working_and_orchestrator(self):
        scratch = self.open_pane('Scratch')
        busy = self.open_pane('Busy', 'working.txt', 'work', working=True)
        self.assertIn('exactly the tab name', self.text('close_session', {'session': 'scratch', 'confirm_name': 'scrat'}, error=True))
        self.assertIn('never closed', self.text('close_session', {'session': 'controller', 'confirm_name': 'Controller'}, error=True))
        self.assertIn('is working', self.text('close_session', {'session': 'busy', 'confirm_name': 'Busy'}, error=True))
        open_tabs = {t['id'] for t in self.app.observe()['tabs']}
        self.assertTrue({scratch['tab'], busy['tab'], self.targets['Controller']['tab']} <= open_tabs)
        self.assertIn('Closed Scratch.', self.text('close_session', {'session': 'scratch', 'confirm_name': 'scratch'}))
        self.assertNotIn(scratch['tab'], {t['id'] for t in self.app.observe()['tabs']})

    def test_rename_requires_current_name_refuses_clashes_and_renames_the_tab(self):
        codex = self.open_pane('codex')
        self.open_pane('Platform work')
        self.assertIn('exactly the current tab name', self.text(
            'rename_session', {'session': 'codex', 'new_name': 'platform', 'confirm_name': 'platform'}, error=True))
        self.assertIn('already exists', self.text(
            'rename_session', {'session': 'codex', 'new_name': 'platform work', 'confirm_name': 'codex'}, error=True))
        self.assertIn('new tab name', self.text(
            'rename_session', {'session': 'codex', 'new_name': '  ', 'confirm_name': 'codex'}, error=True))
        names = {t['id']: t['name'] for t in self.app.observe()['tabs']}
        self.assertEqual(names[codex['tab']], 'codex')
        self.assertIn('Renamed codex to platform.', self.text(
            'rename_session', {'session': 'codex', 'new_name': 'platform', 'confirm_name': 'Codex'}))
        self.assertEqual({t['id']: t['name'] for t in self.app.observe()['tabs']}[codex['tab']], 'platform')
        self.assertIn('platform', self.text('list_sessions', {}))
        self.assertEqual([r['outcome'] for r in self.records('rename_session') if r['phase'] == 'result'], ['renamed'])

    def test_local_orchestrator_controls_only_verified_other_sessions(self):
        from sessions_mcp import SessionConnector

        connector = self.connector(SessionConnector)
        owner = {'threadId': self.orchestrator_thread, 'sessionId': self.orchestrator_thread}

        def call(name, arguments, metadata):
            return voice_mcp.handle(connector, 'local', {'method': 'tools/call', 'id': 1, 'params': {
                'name': name, 'arguments': arguments, '_meta': metadata}}, local=True)

        args = {'name': 'Local worker', 'workspace': 'demo', 'first_message': 'Inspect the demo.'}
        self.assertIn('error', call('ask_orchestrator', {}, owner))
        with patch('sessions_mcp.resolve_caller', side_effect=ValueError('wrong host')) as binding:
            self.assertTrue(call('start_session', args, {})['result']['isError'])
            binding.assert_not_called()
            self.assertTrue(call('start_session', args, owner)['result']['isError'])
            binding.assert_called_once()
        self.assertFalse((self.root / 'codex-argv.json').exists())
        with patch('sessions_mcp.resolve_caller') as binding, patch('agent_launch.validate_model_settings', return_value={}):
            binding.return_value.record = self.targets['Controller']
            self.assertTrue(call('interrupt_session', {'session': 'Controller'}, owner)['result']['isError'])
            launched = call('start_session', args, owner)['result']
            self.assertFalse(launched['isError'], launched)
            self.assertIn('Started Local worker (codex', launched['content'][0]['text'])
            self.assertEqual(len(launched['content']), 1)
            self.assertTrue(call('close_session', {'session': 'Local worker', 'confirm_name': 'other'}, owner)['result']['isError'])
            closed = call('close_session', {'session': 'Local worker', 'confirm_name': 'Local worker'}, owner)['result']
            self.assertIn('Closed Local worker', closed['content'][0]['text'])
            with self.assertRaises(voice_mcp.DeskError):
                connector.launch_source([])

    def test_start_session_passes_first_message_at_launch_with_requested_settings(self):
        with patch('agent_launch.validate_model_settings', return_value={}):
            outside = self.text('start_session', {'name': 'X', 'workspace': '/etc', 'first_message': 'hi', 'provider': 'codex'}, error=True)
            self.assertIn('Nothing was started', outside)
            duplicate = self.text('start_session', {'name': 'notes', 'workspace': 'demo', 'first_message': 'hi', 'provider': 'codex'}, error=True)
            self.assertIn('already exists', duplicate)
            for bad in ({'model': 'gpt-imaginary'}, {'effort': 'turbo'}, {'permissions': 'full'}):
                self.assertIn('Nothing was started', self.text('start_session', {'name': 'Y', 'workspace': 'demo', 'first_message': 'hi',
                                                                                 'provider': 'codex', **bad}, error=True))
            self.assertIn('dash', self.text('start_session', {'name': 'Y', 'workspace': 'demo', 'first_message': '--help', 'provider': 'codex'}, error=True))
            self.assertFalse((self.root / 'codex-argv.json').exists())
            message = 'Summarise the demo folder. Café ✓ "quoted"'
            text = self.text('start_session', {'name': 'New one', 'workspace': 'demo', 'first_message': message,
                                               'provider': 'codex', 'effort': 'xhigh'})
        self.assertIn('Started New one (codex, gpt-6-astra, xhigh effort', text)
        self.assertIn('given to it at launch, word for word', text)
        self.assertIn('The tab shows "gpt-6-astra xhigh"', text)
        argv = json.loads((self.root / 'codex-argv.json').read_text())
        self.assertEqual(argv[-1], message)
        self.assertIn('check_for_update_on_startup=false', argv)
        self.assertEqual(argv[argv.index('--model') + 1], 'gpt-6-astra')
        self.assertIn('model_reasoning_effort="xhigh"', argv)
        listed = self.text('list_sessions')
        self.assertIn('New one (codex, ready)', listed)
        self.assertNotIn(b'Summarise', self.typed('Controller'))
        phases = [r['phase'] for r in self.records('start_session')]
        self.assertEqual(phases[-2:], ['attempt', 'result'])
        self.assertNotIn('token', self.log.read_text())

    def test_claude_launch_carries_permissions_and_defaults_from_logans_settings(self):
        seen = {}
        def issue(spec):
            seen.update(spec['task'])
            raise ValueError('stopped by test')
        with patch.object(self.app.task_sessions, 'issue', side_effect=issue):
            refused = self.text('start_session', {'name': 'Cal', 'workspace': 'demo', 'first_message': 'Read both calendars.',
                                                  'permissions': 'full'})
        self.assertIn('Not started: stopped by test', refused)
        self.assertEqual({k: seen[k] for k in ('provider', 'model', 'effort', 'permission_mode')},
                         {'provider': 'claude', 'model': 'opus', 'effort': 'high', 'permission_mode': 'bypassPermissions'})
        self.assertEqual(seen['prompt'], 'Read both calendars.')

    def test_tabs_without_a_confirmed_conversation_are_listed_not_hidden(self):
        window = tmux(self.socket, 'new-window', '-d', '-P', '-F', '#{window_id}', '-t', 'tabs:', '-n', 'Stuck codex', 'exec codex')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and 'Update available' not in tmux(self.socket, 'capture-pane', '-p', '-t', window):
            time.sleep(0.05)
        tmux(self.socket, 'new-window', '-d', '-t', 'tabs:', '-n', 'Plain shell', 'sh')
        listed = self.text('list_sessions')
        self.assertIn('Stuck codex (codex, starting: tab exists, conversation not confirmed yet)', listed)
        self.assertIn('Plain shell (shell, no agent (running sh))', listed)
        shown = self.text('get_session', {'session': 'stuck codex'})
        self.assertIn('Update available', shown)
        self.assertIn('2. Skip', shown)
        self.assertIn('no confirmed conversation yet', self.text('send_to_session', {'session': 'stuck codex', 'text': 'hi'}, error=True))
        self.assertIn('Stuck codex is starting', self.text('what_needs_me'))
        self.assertIn('Closed Stuck codex.', self.text('close_session', {'session': 'stuck codex', 'confirm_name': 'Stuck codex'}))

    def test_orchestrator_is_found_by_conversation_after_a_restart(self):
        rows, _ = self.connector().sessions()
        target = self.connector().orchestrator(rows)
        self.assertEqual(target['name'], 'Controller')
        self.assertNotIn('stale', target['identity'])
        self.assertIn('never closed', self.text('close_session', {'session': 'controller', 'confirm_name': 'Controller'}, error=True))
        self.assertEqual(self.typed('Controller'), b'')

    def test_status_comes_from_the_desk_and_unknown_says_why(self):
        target = self.open_pane('Odd')
        def unknown(agent, thread=None):
            return {'state': 'unknown', 'turn_id': None, 'source': 'claude_hooks',
                    'reason': 'Claude lifecycle and latest transcript do not agree', 'observed_at': None}
        with patch('agent_activity.AgentActivity.read', side_effect=unknown):
            self.assertIn('Odd (codex, unknown (Claude lifecycle and latest transcript do not agree))', self.text('list_sessions'))
            self.assertIn('Odd is unknown (Claude lifecycle and latest transcript do not agree).', self.text('get_session', {'session': 'odd'}))
            self.assertIn('not working; nothing was interrupted', self.text('interrupt_session', {'session': 'odd'}))
        self.assertEqual(self.typed('Odd'), b'')

    def turn_end(self, name, pane, text):
        """Drive the Desk's own readback poll: working, then finished with a reply."""
        thread = str(uuid.UUID(int=int(tmux(self.socket, 'display-message', '-p', '-t', pane, '#{pane_pid}'))))
        def history(agent):
            return {'turns': [{'id': 'reply-' + agent['thread_id'], 'status': 'completed', 'items': [
                {'type': 'agentMessage', 'phase': 'final_answer', 'text': text if agent['thread_id'] == thread else 'Other.'}]}]}
        with patch('reply_watch.history', side_effect=history):
            flag = self.root / ('working' + pane.replace('%', '-'))
            flag.write_text('1')
            self.app.readback_preparation.poll(self.app.readback_agents())
            flag.unlink()
            self.app.readback_preparation.poll(self.app.readback_agents())

    def test_turn_ends_reach_each_conversation_once_with_resolved_items(self):
        (self.run_root / 'orchestrator' / 'ledger.md').write_text(
            '# Ledger\n## Recently done\n- Desk binding hook added.\n## Resolved (voice feed reads this)\n'
            '- ask_orchestrator session not open: fixed 11-20; lasting fix in BRIEF-3.\n## Open\n- Something parked.\n')
        feed = self.open_pane('Feed')
        self.app.readback_preparation.poll(self.app.readback_agents())
        self.turn_end('Feed', feed['pane'], '**QC finished.** 18 of 19 samples passed. Sample 7 failed depth.')
        events = [json.loads(l) for l in (self.root / 'turn-ends.jsonl').read_text().splitlines()]
        self.assertEqual([(e['label'], e['state']) for e in events if e['label'] == 'Feed'], [('Feed', 'ready')])
        self.new_conversation()
        first = self.call('list_sessions')['content']
        digest = next(c['text'] for c in first if c['text'].startswith('Since you last checked'))
        self.assertIn('Feed (codex) finished, with a reply', digest)
        self.assertIn('QC finished. 18 of 19 samples passed.', digest)
        self.assertIn('Resolved: ask_orchestrator session not open', digest)
        self.assertLessEqual(len(digest), 900)
        self.assertTrue(any('standing rules' in c['text'] for c in first))
        again = self.call('list_sessions')['content']
        self.assertEqual(len(again), 1, again)
        self.turn_end('Feed', feed['pane'], 'Second pass done. All clear.')
        later = self.call('list_sessions')['content']
        self.assertEqual(len(later), 2, later)
        self.assertIn('Second pass done.', later[1]['text'])
        self.assertNotIn('Resolved:', later[1]['text'])
        other = self.new_conversation()
        fresh = self.call('get_session', {'session': 'feed'})['content']
        self.assertIn('Second pass done.', fresh[1]['text'])
        self.assertNotEqual(other, None)

    def test_updates_cap_and_resolved_items_are_not_reraised(self):
        (self.run_root / 'orchestrator' / 'ledger.md').write_text(
            '## Resolved\n- ask_orchestrator session not open: fixed 11-20 by the orchestrator.\n')
        now = time.time()
        with (self.root / 'turn-ends.jsonl').open('w') as stream:
            for number in range(30):
                stream.write(json.dumps({'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now - 600 + number)),
                                         'label': f'session {number}', 'provider': 'claude', 'state': 'ready',
                                         'summary': f'Turn {number} done.'}) + '\n')
        self.new_conversation()
        content = self.call('list_sessions')['content']
        digest = content[1]['text']
        self.assertLessEqual(len(digest), 900)
        self.assertIn('Resolved: ask_orchestrator', digest.split('\n')[1])
        self.assertIn('session 29', digest.split('\n')[2])
        self.assertIn('more: call get_updates', digest)
        threads = self.run_root / 'orchestrator' / 'open-threads.md'
        threads.write_text(threads.read_text() + '- ask_orchestrator says the session is not open again?\n')
        updates = self.text('get_updates', {'since': '1h'})
        self.assertTrue(updates.startswith('Updates'))
        self.assertIn('Resolved: ask_orchestrator session not open', updates)
        self.assertIn('[marked resolved: ask_orchestrator session not open', updates)
        self.assertIn('session 0', updates)
        self.assertLessEqual(len(updates), 2700)
        quiet = self.text('get_updates')
        self.assertTrue(quiet.startswith('Nothing new since this conversation last checked.'), quiet)
        self.assertIn('Resolved: ask_orchestrator', quiet)
        self.assertIn('hours', self.text('get_updates', {'since': 'yesterday'}, error=True))

    def test_what_needs_me_lists_waiting_unread_and_dated_items(self):
        perm = self.open_pane('Perm', 'permission.txt', 'prompt')
        done = self.open_pane('Done')
        (self.root / 'tmux-status.json').write_text(json.dumps({f"codex:{done['thread_id']}": {'unread': True}}))
        text = self.text('what_needs_me')
        self.assertIn('Waiting on you: Perm is waiting on a permission prompt', text)
        self.assertIn('Unread finished replies: Done.', text)
        self.assertNotIn('Dog Data', text.split('Unread finished replies:')[1].split('\n')[0])
        self.assertIn('George: await his reply', text)
        self.assertEqual(self.typed('Perm'), b'')


class BrainTools(__import__('unittest').TestCase):
    def test_loops_and_search_read_every_scope_socket_and_report_missing_ones(self):
        import socket as socket_module, tempfile
        folder = Path(tempfile.mkdtemp(prefix='brain-', dir='/tmp'))
        (folder / 'work-monitor').mkdir()
        server = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
        server.bind(str(folder / 'work-monitor' / 'monitor.sock'))
        server.listen()
        seen = []

        def serve():
            for _ in range(2):
                client, _ = server.accept()
                with client, client.makefile('rwb') as stream:
                    request = json.loads(stream.readline())
                    seen.append(request)
                    result = ({'loops': [{'loop_id': 'L1', 'title': 'Approve sprint invoice', 'kind': 'decision_needed',
                                          'priority': 'now', 'counterpart': 'Kevelin', 'due_at': None}]}
                              if request['tool'] == 'loops_list' else
                              {'results': [{'ref': 'e1', 'kind': 'source_event', 'title': 'gmail', 'when': 1795000000,
                                            'snippet': 'Sam shipped the DNA samples'}]})
                    stream.write((json.dumps({'result': result}) + '\n').encode())
                    stream.flush()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        connector = voice_mcp.VoiceConnector(None, folder, folder / 'c.json', folder / 'log.jsonl', folder / 'rules.md')
        loops = connector.loops_list({})
        self.assertIn('[now] Approve sprint invoice (decision_needed / Kevelin; no evidence date) id=work:L1', loops)
        self.assertIn('personal, jev memory unavailable', loops)
        found = connector.brain_search({'query': 'Sam DNA', 'scope': 'work'})
        self.assertIn('Sam shipped the DNA samples', found)
        self.assertNotIn('unavailable', found)
        thread.join(5)
        server.close()
        self.assertEqual([r['tool'] for r in seen], ['loops_list', 'brain_search'])
        self.assertEqual(seen[1]['arguments'], {'query': 'Sam DNA', 'limit': 8})
        with self.assertRaises(ValueError):
            connector.loops_feedback({'loop': 'L1', 'verdict': 'done'})


class ContextTools(__import__('unittest').TestCase):
    def setUp(self):
        import tempfile
        import voice_context
        self.vc = voice_context
        self.home = Path(tempfile.mkdtemp(prefix='voice-home-', dir='/tmp')).resolve()
        claude, codex = self.home / '.claude' / 'projects', self.home / '.codex' / 'sessions'
        self.patches = [patch.object(voice_context, 'HOME', self.home), patch.object(voice_context, 'CLAUDE_ROOT', claude),
                        patch.object(voice_context, 'CODEX_ROOTS', (codex,)),
                        patch.object(voice_context, 'CODEX_INDEX', self.home / '.codex' / 'session_index.jsonl')]
        for p in self.patches:
            p.start()
        self.claude_id, self.codex_id = str(uuid.uuid4()), str(uuid.uuid4())
        (claude / '-home-logan-repo').mkdir(parents=True)
        rows = [{'type': 'user', 'timestamp': '2026-12-01T10:00:00Z', 'message': {'content': 'Ship the B-locus genotyper UI'}},
                {'type': 'user', 'isMeta': True, 'message': {'content': 'meta noise'}},
                {'type': 'assistant', 'timestamp': '2026-12-01T10:01:00Z',
                 'message': {'content': [{'type': 'tool_use', 'name': 'Bash'}, {'type': 'text', 'text': 'The genotyper UI is deployed.'}]}},
                {'type': 'user', 'message': {'content': '<system-reminder>skip</system-reminder>'}}]
        (claude / '-home-logan-repo' / f'{self.claude_id}.jsonl').write_text('\n'.join(json.dumps(r) for r in rows))
        day = codex / '2026' / '12' / '01'
        day.mkdir(parents=True)
        rows = [{'type': 'session_meta', 'payload': {'cwd': str(self.home / 'proj')}},
                {'type': 'response_item', 'timestamp': '2026-12-01T11:00:00Z',
                 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Audit the AWS spend'}]}},
                {'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'shell'}},
                {'type': 'response_item', 'timestamp': '2026-12-01T11:05:00Z',
                 'payload': {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'S3 is the AWS spend driver.'}]}}]
        (day / f'rollout-2026-12-01T11-00-00-{self.codex_id}.jsonl').write_text('\n'.join(json.dumps(r) for r in rows))
        (self.home / '.codex' / 'session_index.jsonl').write_text(json.dumps({'id': self.codex_id, 'thread_name': 'AWS audit'}) + '\n')

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_transcripts_are_searched_and_read_in_full_without_tool_noise(self):
        found = self.vc.search_transcripts('aws spend')
        self.assertIn('AWS audit', found)
        self.assertIn(f'id={self.codex_id}', found)
        self.assertIn('2 matching messages', found)
        self.assertNotIn(self.claude_id, found)
        self.assertIn('No transcript', self.vc.search_transcripts('nonexistent words'))
        provider, path = self.vc.find_transcript(self.claude_id)
        self.assertEqual(provider, 'claude')
        text = self.vc.read_transcript(provider, path)
        self.assertIn('[0] User 2026-12-01 10:00:\nShip the B-locus genotyper UI', text)
        self.assertIn('[1] Claude', text)
        self.assertIn('whole conversation', text)
        for noise in ('meta noise', 'skip', 'Bash'):
            self.assertNotIn(noise, text)
        provider, path = self.vc.find_transcript(self.codex_id[:13])
        self.assertEqual(provider, 'codex')
        self.assertIn('Codex', self.vc.read_transcript(provider, path))

    def test_transcript_pages_walk_older_and_newer(self):
        provider, path = self.vc.find_transcript(self.claude_id)
        with path.open('a') as stream:
            for i in range(6):
                stream.write('\n' + json.dumps({'type': 'user', 'message': {'content': f'message {i} ' + 'x' * 600}}))
        newest = self.vc.read_transcript(provider, path, chars=1300)
        self.assertIn('message 5', newest)
        self.assertNotIn('Ship the B-locus', newest)
        before = int(re.search(r'before=(\d+)', newest).group(1))
        oldest = self.vc.read_transcript(provider, path, after=0, chars=1300)
        self.assertIn('Ship the B-locus', oldest)
        self.assertIn('newer: after=', oldest)
        self.assertIn(f'message {before - 3}', self.vc.read_transcript(provider, path, before=before, chars=1300))

    def test_read_file_pages_text_lists_folders_and_refuses_secrets(self):
        notes = self.home / 'notes'
        notes.mkdir()
        (notes / 'plan.md').write_text('A' * 900 + 'TAIL')
        (notes / '.env').write_text('KEY=1')
        (self.home / '.ssh').mkdir()
        (self.home / '.ssh' / 'config').write_text('Host x')
        first = self.vc.read_file('notes/plan.md', limit=500)
        self.assertIn('offset=500', first)
        self.assertIn('TAIL', self.vc.read_file(str(notes / 'plan.md'), offset=500))
        listing = self.vc.read_file(str(notes))
        self.assertIn('plan.md', listing)
        self.assertNotIn('.env', listing)
        for bad in ('notes/.env', '.ssh/config', '/etc/passwd', 'notes/../../etc', 'my-api-token.txt'):
            with self.assertRaises(ValueError, msg=bad):
                self.vc.read_file(bad)

    def test_raw_slack_calendar_and_mail_lines_read_cleanly(self):
        block = ('Channel: DM with Manny Participants: 2 (ID: D1)\nFrom: Manny (ID: U1)\nTime: 2026-12-01 13:15:09\n'
                 'Message_ts: 1.2\nPermalink: https://x\nText: Element install moved\nto Monday')
        self.assertEqual(self.vc.slack_line(block, 'slack-dms', 'Dec 01'),
                         'DM with Manny, Manny, 2026-12-01 13:15: Element install moved to Monday')
        broken = '{"summary": "Protocol training", "start": "2026-12-03T15:00:00-05:00", "display_url": "https://cal/[redac'
        event = self.vc.calendar_event({'event': {'text': broken}})
        self.assertEqual((event['summary'], event['start']), ('Protocol training', '2026-12-03T15:00:00-05:00'))
        def mail(sender, *labels):
            return {'headers': {'from': sender, 'subject': 's', 'date': sender}, 'labels': list(labels), 'text': 't'}
        payload = {'kind': 'gmail_threads', 'threads': [{'messages': [
            mail('Kyla', 'CATEGORY_PERSONAL', 'INBOX'), mail('Manny', 'INBOX'), mail('me', 'SENT'),
            mail('Venmo', 'CATEGORY_UPDATES', 'IMPORTANT'), mail('REI', 'CATEGORY_PROMOTIONS'),
            mail('Scam', 'CATEGORY_PERSONAL', 'SPAM'), mail('draft', 'DRAFT')]}]}
        kept = self.vc.event_lines('personal-gmail', payload, 0, important_only=True)
        self.assertEqual([line.split(' from ')[1].split(':')[0] for line in kept], ['Kyla', 'Manny', 'me'])
        self.assertEqual(len(self.vc.event_lines('personal-gmail', payload, 0)), 7)

    def test_monitor_events_calendar_and_health_come_from_the_raw_tables(self):
        import sqlite3
        db = self.home / 'team.sqlite3'
        now = time.time()
        with sqlite3.connect(db) as con:
            con.execute('create table source_events (source_id text, payload text, accepted_at real)')
            con.execute('create table source_monitor_status (source_id text, last_success_at real, last_error text)')
            con.execute('create table responsibility_backoff (responsibility_id text, failures int, until real, last_error text)')
            gmail = {'kind': 'gmail_threads', 'threads': [{'messages': [{'headers': {'from': 'Sam', 'subject': 'Samples',
                                                                                     'date': 'Tue, 1 Dec 2026 09:00'},
                                                                         'text': 'DNA shipped today'}]}]}
            slack = {'kind': 'slack_messages', 'messages': {'text': 'Manny: Element install moved to Monday'}}
            soon = time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(now + 7200))
            def cal(eid, summary, change='created', status='confirmed'):
                return {'kind': 'calendar_evidence', 'event_id': eid, 'change': change,
                        'event': {'text': json.dumps({'summary': summary, 'start': soon, 'status': status})}}
            for source, payload, at in [('work-gmail', gmail, now - 60), ('slack-dms', slack, now - 30),
                                        ('local-work-sessions', {'kind': 'session_evidence', 'text': 'quiet'}, now - 10),
                                        ('work-gmail', gmail, now - 5 * 86400),
                                        ('connected-calendars', cal('a', 'BLU Dog advisory'), now - 100),
                                        ('connected-calendars', cal('b', 'Cancelled sync'), now - 100),
                                        ('connected-calendars', cal('b', 'Cancelled sync', 'not_returned_in_completed_window'), now - 50),
                                        ('connected-calendars', cal('c', 'Dropped', status='cancelled'), now - 50)]:
                con.execute('insert into source_events values (?, ?, ?)', (source, json.dumps(payload), at))
            con.execute("insert into source_monitor_status values ('work-gmail', ?, null), ('slack-dms', ?, 'HTTP 401')",
                        (now - 60, now - 9 * 3600))
            con.execute("insert into responsibility_backoff values ('monitor:work:awareness', 50, 0, 'ValueError: bound')")
        monitors = {'work': db}
        recent = self.vc.recent_events(monitors, hours=24)
        self.assertEqual(len(recent), 2)
        self.assertIn('Element install', recent[0])
        self.assertIn('[work] email', recent[1])
        self.assertIn('DNA shipped today', recent[1])
        self.assertIn('quiet', self.vc.recent_events(monitors, hours=24, source='local-work')[0])
        self.assertEqual(len(self.vc.recent_events(monitors, hours=24 * 7, source='gmail')), 1)
        self.assertEqual(len(self.vc.recent_events(monitors, hours=24, query='Element')), 1)
        self.assertEqual([title for _, title, _ in self.vc.upcoming(monitors, now)], ['BLU Dog advisory'])
        health = '\n'.join(self.vc.source_health(monitors, now))
        self.assertIn('monitor:work:awareness failing (50 in a row)', health)
        self.assertIn('slack-dms last ok 9.0h ago (HTTP 401)', health)
        self.assertNotIn('work-gmail', health)

    def test_sessions_show_their_first_message_and_resolve_by_it(self):
        connector = voice_mcp.VoiceConnector(None, self.home, self.home / 'c.json', self.home / 'log', self.home / 'rules')
        rows = [{'name': 'codex', 'tab': '@1', 'pane': '%1', 'identity': 'i1', 'provider': 'codex', 'thread_id': self.codex_id,
                 'confirmed': True, 'state': 'ready'},
                {'name': 'notes', 'tab': '@2', 'pane': '%2', 'identity': 'i2', 'provider': None, 'thread_id': None,
                 'confirmed': False, 'state': 'shell'}]
        connector.sessions = lambda: (rows, {})
        self.assertIn('codex (codex, ready) about: "Audit the AWS spend"', connector.list_sessions({}))
        self.assertEqual(connector.resolve('aws audit', conversation=True)[0]['name'], 'codex')
        with self.assertRaises(voice_mcp.DeskError):
            connector.resolve('vet school', conversation=True)

    def test_query_matches_word_starts_and_drive_keeps_one_copy_per_document(self):
        import sqlite3
        db, now = self.home / 'q.sqlite3', time.time()
        doc = {'documents': [{'name': 'Gantt', 'mime_type': 'document', 'text': 'GBLUP baseline\nBLU Dog advisory row'}]}
        mail = {'kind': 'gmail_threads', 'threads': [{'messages': [{'headers': {'from': 'Jim', 'subject': 'BLU Dog notes'},
                                                                   'text': 'notes attached'}]}]}
        gblup = {'documents': [{'name': 'Model', 'mime_type': 'document', 'text': 'GBLUP only'}]}
        with sqlite3.connect(db) as con:
            con.execute('create table source_events (source_id text, payload text, accepted_at real)')
            for payload, at in [(doc, now - 10), (doc, now - 20), (mail, now - 30), (gblup, now - 40)]:
                con.execute('insert into source_events values (?, ?, ?)', ('drive' if 'documents' in payload else 'personal-gmail',
                                                                            json.dumps(payload), at))
        found = self.vc.recent_events({'personal': db}, hours=1, query='blu dog')
        self.assertEqual(len(found), 2)
        self.assertIn('drive', found[0])
        self.assertIn('BLU Dog notes', found[1])


class PromptParsing(__import__('unittest').TestCase):
    def test_captured_claude_screens(self):
        permission = voice_mcp.find_prompt((SCREENS / 'permission.txt').read_text())
        self.assertEqual(permission['kind'], 'permission')
        self.assertEqual([o['label'] for o in permission['options']][0::3], ['Yes', 'No'])
        self.assertIn('touch probe-file.txt', permission['context'])
        self.assertNotIn('Tip:', permission['context'])
        question = voice_mcp.find_prompt((SCREENS / 'question.txt').read_text())
        self.assertEqual(question['question'], 'Which color do you prefer?')
        self.assertEqual(question['options'][1]['detail'], 'A cool color.')
        self.assertIsNone(voice_mcp.find_prompt((SCREENS / 'working.txt').read_text()))

    def test_codex_menus_are_prompts_that_enter_confirms(self):
        hooks = voice_mcp.find_prompt("› Ask Codex to do anything\n  ? for shortcuts\n  Hooks need review\n  4 hooks are new or changed.\n"
                                      "  Hooks can run outside the sandbox after you trust them.\n› 1. Review hooks\n"
                                      "  2. Trust all and continue\n  3. Continue without trusting (hooks won't run)\n"
                                      "  enter confirm · esc skip\n")
        self.assertEqual([o['label'] for o in hooks['options']],
                         ['Review hooks', 'Trust all and continue', "Continue without trusting (hooks won't run)"])
        self.assertTrue(hooks['confirm'])
        self.assertTrue(voice_mcp.find_prompt('  Update available\n> 1. Update now\n  2. Skip\n  enter continue · esc skip\n')['confirm'])
        self.assertFalse(voice_mcp.find_prompt((SCREENS / 'permission.txt').read_text())['confirm'])
        self.assertFalse(voice_mcp.find_prompt((SCREENS / 'question.txt').read_text())['confirm'])

    def test_plain_numbered_lists_are_not_prompts(self):
        self.assertIsNone(voice_mcp.find_prompt('Plan:\n1. Build\n2. Test\n\n❯ \n? for shortcuts'))
        self.assertIsNone(voice_mcp.find_prompt('Pick:\n❯ 1. Build\n  2. Test\n'))


class TurnRecord(__import__('unittest').TestCase):
    """What the connector says about turns, from hook rows written to a throwaway record."""

    def setUp(self):
        import tempfile
        import turn_store
        self.turn_store = turn_store
        self.root = Path(tempfile.mkdtemp(prefix='voice-turns-', dir='/tmp'))
        self.db = self.root / 'context.sqlite3'
        self.connector = voice_mcp.VoiceConnector(voice_mcp.Desk('http://127.0.0.1:9'), self.root, self.root / 'command.json',
                                                  self.root / 'log.jsonl', self.root / 'rules.md', turn_log=None, poll=0.05,
                                                  context_db=self.db)
        self.sid = str(uuid.uuid4())

    def hook(self, event, at, **extra):
        return self.turn_store.record({'hook_event_name': event, 'session_id': self.sid, 'cwd': '/tmp/demo', **extra},
                                      'claude', self.db, now=at)

    def turn(self, con, row):
        return self.connector.events(con, 'where id = ?', (row,))[0]

    def test_a_harness_message_mid_turn_does_not_hide_logans_ask_or_its_reply(self):
        ask = self.hook('UserPromptSubmit', 100, prompt='Fix the login bug')
        note = self.hook('UserPromptSubmit', 110, prompt='<task-notification>build finished</task-notification>')
        self.hook('Stop', 120, last_assistant_message='Login is fixed.')
        with self.connector.store() as con:
            line = self.connector.session_brief(con, self.sid)
            self.assertIn(f'turn #{ask}', line)
            self.assertIn('by Logan: "Fix the login bug"', line)
            self.assertIn('"Login is fixed."', line)
            self.assertNotIn('task-notification', line)
            self.assertNotIn('later message', line)
            self.assertNotIn('no end recorded', line)
            self.assertIn('Not Logan', self.connector.turn_brief(con, self.turn(con, note)))
            said = self.connector.outcome(self.turn(con, ask), 0)
        self.assertIn('It finished', said)
        self.assertIn('Login is fixed.', said)

    def test_a_message_cut_off_by_its_session_exiting_is_not_answered_by_a_later_reply(self):
        lost = self.hook('UserPromptSubmit', 100, prompt='List the cenotes')
        self.hook('SessionEnd', 110, reason='other')
        with self.connector.store() as con:
            self.assertIn('never answered: its session exited', self.connector.session_brief(con, self.sid))
            tab = {'thread_id': self.sid, 'closed': True, 'confirmed': True, 'name': 'trip', 'provider': 'claude', 'seen': 110}
            self.assertIn(f'Turn #{lost} was never answered: its session exited', self.connector.session_view(con, tab, [], False))
        self.hook('SessionStart', 200, source='resume')
        again = self.hook('UserPromptSubmit', 210, prompt='List the cenotes again')
        self.hook('Stop', 220, last_assistant_message='Three cenotes.')
        with self.connector.store() as con:
            line = self.connector.turn_brief(con, self.turn(con, lost))
            self.assertIn('never answered: its session exited', line)
            self.assertNotIn('Three cenotes', line)
            self.assertIn('"Three cenotes."', self.connector.turn_brief(con, self.turn(con, again)))
            view = self.connector.turn_view(con, self.turn(con, lost), self.connector.known(con), [])
            self.assertIn('Never answered: its session exited', view)
            self.assertNotIn('Three cenotes', view)
        other = self.sid = str(uuid.uuid4())
        self.hook('UserPromptSubmit', 300, prompt='Plan Monday')
        with self.connector.store() as con:
            self.assertIn('no end recorded yet', self.connector.session_brief(con, other))
            self.assertIn('no reply was recorded before its tab closed', self.connector.session_brief(con, other, closed=True))

    def test_one_reply_for_two_of_logans_messages_is_said_plainly(self):
        first = self.hook('UserPromptSubmit', 100, prompt='Fix the login bug')
        second = self.hook('UserPromptSubmit', 110, prompt='Also bump the version')
        self.hook('Stop', 120, last_assistant_message='Both done.')
        with self.connector.store() as con:
            line = self.connector.turn_brief(con, self.turn(con, first))
            self.assertIn(f"Logan's later message #{second}", line)
            self.assertIn('"Both done."', line)
            self.assertNotIn('later message', self.connector.turn_brief(con, self.turn(con, second)))
            view = self.connector.turn_view(con, self.turn(con, first), self.connector.known(con), [])
            self.assertIn(f'Logan sent a later message (#{second})', view)
            self.assertIn('Both done.', view)
            self.assertNotIn('no recorded reply', view)
            self.assertIn(f"also answers Logan's later message #{second}", self.connector.outcome(self.turn(con, first), 0))

    def test_a_running_turn_reports_what_it_waits_on_and_not_a_false_end(self):
        ask = self.hook('UserPromptSubmit', 100, prompt='Deploy it')
        with self.connector.store() as con:
            self.assertIn('no end recorded yet', self.connector.session_brief(con, self.sid))
            self.assertIn('Still working', self.connector.outcome(self.turn(con, ask), 0))
        self.hook('Notification', 105, message='Claude needs your approval for the plan', notification_type='plan')
        with self.connector.store() as con:
            self.assertIn('needs your approval', self.connector.outcome(self.turn(con, ask), 0))
        self.hook('Stop', 130, last_assistant_message='Deployed.')
        with self.connector.store() as con:
            self.assertIsNone(self.connector.waiting(con, self.sid))
            self.assertEqual(con.execute("select count(*) from events where kind = 'no_reply'").fetchone()[0], 0)

    def test_voice_calls_keep_what_logan_said_and_the_start_of_what_was_read(self):
        self.connector.note_call('me|conv-12345678', 'timeline', {}, 'what is going on', 'Time: Saturday. ' + 'x' * 3000, False)
        self.connector.note_call('me|conv-12345678', 'send', {'to': 'Dog Data', 'text': 'go'}, 'tell dog data to go', 'Sent. ' + 'y' * 3000, False)
        with self.connector.store() as con:
            rows = self.connector.events(con, "where kind = 'voice' order by id")
        self.assertEqual([r['session'] for r in rows], ['conv-12345678'] * 2)
        self.assertEqual(rows[0]['text'], 'what is going on')
        self.assertTrue(rows[0]['detail']['result'].startswith('Time: Saturday.'))
        self.assertGreater(len(rows[0]['detail']['result']), 1000)
        self.assertLess(len(rows[1]['detail']['result']), 400)

