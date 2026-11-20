import base64
from pathlib import Path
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
                                             self.command_config, self.log, self.rules, ask_wait=10, poll=0.2)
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

    def post(self, body, token=None, host='voice.example.test', method='POST', port=None):
        headers = {'Host': host, 'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'}
        if token is not False:
            headers['Cf-Access-Jwt-Assertion'] = token or self.signer.token(self.issuer)
        data = json.dumps(body).encode() if method == 'POST' else None
        request = Request(f'http://127.0.0.1:{port or self.mcp.server_port}/', data=data, headers=headers, method=method)
        try:
            with build_opener(ProxyHandler({})).open(request, timeout=60) as response:
                raw = response.read()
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
        self.assertLessEqual({'get_briefing', 'list_sessions', 'get_session_tail', 'send_to_session', 'ask_orchestrator', 'check_reply'},
                             {t['name'] for t in body['result']['tools']})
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

    def test_briefing_combines_live_sessions_briefs_and_threads(self):
        text = self.call('get_briefing')['content'][0]['text']
        self.assertIn('Live sessions: ', text)
        self.assertIn('Dog Data', text)
        self.assertIn('Fri Nov 20: Kyla asked to meet', text)
        self.assertIn('George: await his reply', text)
        self.assertIn('Personal brief unavailable', text)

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

    def test_ask_orchestrator_returns_spoken_reply_when_it_arrives(self):
        question = 'What is the B-locus run doing?'
        sent_text = voice_mcp.VOICE_PREFIX + question
        self.replies[sent_text] = 'Spoken: The B-locus run is ten minutes in with no failures.\n\nFull detail: 57 of 340 runs done.'
        result = self.call('ask_orchestrator', {'question': question})
        text = result['content'][0]['text']
        self.assertFalse(result['isError'], result)
        self.assertIn('The B-locus run is ten minutes in with no failures.', text)
        self.assertNotIn('57 of 340', text)
        self.assertIn(question.encode(), self.received('Controller'))
        self.assertIn(b'[Voice request from Logan', self.received('Controller'))
        self.assertEqual(self.received('Dog Data') + self.received('Notes'), b'')

    def test_slow_orchestrator_reports_still_working_then_reply_can_be_checked(self):
        result = self.call('ask_orchestrator', {'question': 'Summarise the paper review.', 'wait_seconds': 0})
        text = result['content'][0]['text']
        self.assertIn('still working', text)
        reference = text.split('Reference ')[1][:8]
        sent = next(json.loads(l) for l in self.log.read_text().splitlines() if '"ask_orchestrator"' in l)
        self.replies[sent['text']] = 'The paper review has two open comments.'
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            checked = self.call('check_reply', {'reference': reference})['content'][0]['text']
            if 'replied' in checked:
                break
            time.sleep(0.3)
        self.assertIn('The paper review has two open comments.', checked)

    def test_session_tail_reads_screen_without_changing_selection(self):
        selected = self.app.observe()['selected']
        result = self.call('get_session_tail', {'session': 'notes'})
        self.assertFalse(result['isError'], result)
        self.assertIn('Notes is', result['content'][0]['text'])
        self.assertEqual(self.app.observe()['selected'], selected)

    def test_missing_orchestrator_or_desk_sends_nothing(self):
        self.command_config.write_text(json.dumps({'agent_orchestrator': {'identity': '1:2:claude:gone'}}))
        result = self.call('ask_orchestrator', {'question': 'hello?'})
        self.assertTrue(result['isError'])
        self.assertIn('not open', result['content'][0]['text'])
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
os.write(1, b'\x1b[?2004h')
while True:
    data = os.read(0, 65536)
    with open(log, 'ab') as stream:
        stream.write(data)
    if mode == 'prompt' and data.isdigit():
        show('Chose ' + data.decode() + '\n\n> \n')
    elif mode in ('prompt', 'work') and data == b'\x1b':
        if os.path.exists(flag):
            os.remove(flag)
        show('Interrupted\n\n> \n')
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

        def activity(agent, thread=None):
            working = (test.root / ('working' + agent['pane_id'].replace('%', '-'))).exists()
            return {'state': 'working' if working else 'ready', 'turn_id': 'reply-' + str(agent.get('thread_id')),
                    'source': 'synthetic', 'observed_at': None}
        mocked = patch('agent_activity.AgentActivity.read', side_effect=activity)
        mocked.start()
        self.addCleanup(mocked.stop)

        self.turns = {}
        def read_page(provider, thread_id, binding=None, before=None):
            turns = self.turns.get(thread_id, [])
            if before is None:
                return {'turns': turns[-20:], 'nextCursor': 'older' if len(turns) > 20 else None}
            return {'turns': turns[:-20], 'nextCursor': None}
        mocked = patch('server.conversation_page', side_effect=read_page)
        mocked.start()
        self.addCleanup(mocked.stop)

    def connector(self):
        connector = voice_mcp.VoiceConnector(voice_mcp.Desk(f'http://127.0.0.1:{self.desk.server_port}'), self.run_root,
                                             self.command_config, self.log, self.rules, ask_wait=10, poll=0.2,
                                             workspace_roots=[self.workspaces, self.root],
                                             launch_defaults={'claude': {'model': 'opus', 'effort': 'high'},
                                                              'codex': {'model': 'test-model', 'effort': 'high'}},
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
                                 port=self.mcp_port)
        self.assertEqual(status, 200, body)
        return body['result']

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
        self.assertEqual(set(tools), {'get_briefing', 'list_sessions', 'get_session_tail', 'send_to_session', 'ask_orchestrator',
                                      'check_reply', 'get_session', 'get_history', 'respond_to_prompt', 'interrupt_session',
                                      'start_session', 'close_session', 'what_needs_me'})
        for name in ('respond_to_prompt', 'interrupt_session', 'start_session', 'close_session'):
            self.assertFalse(tools[name]['annotations']['readOnlyHint'], name)
        for name in ('get_session', 'get_history', 'what_needs_me'):
            self.assertTrue(tools[name]['annotations']['readOnlyHint'], name)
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
        self.assertIn('Perm is waiting for you.', short)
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

    def test_get_history_pages_older_turns(self):
        target = self.open_pane('Hist')
        self.turns[target['thread_id']] = [
            {'id': f't{i}', 'status': 'completed', 'items': [
                {'type': 'userMessage', 'content': [{'type': 'text', 'text': f'question {i}'}]},
                {'type': 'agentMessage', 'text': f'answer {i}'}]} for i in range(25)]
        seen, before = [], None
        for _ in range(10):
            text = self.text('get_history', {'session': 'hist', **({'before': before} if before else {})})
            seen.extend(int(n) for n in re.findall(r'answer (\d+)', text))
            if 'before=' not in text:
                self.assertIn('start of this conversation', text)
                break
            before = text.rsplit('before=', 1)[1].strip()
        self.assertEqual(sorted(seen), list(range(25)))
        self.assertEqual(len(seen), 25)
        self.assertTrue(self.call('get_history', {'session': 'hist', 'before': '!!'})['isError'])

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

    def test_start_session_launches_then_sends_first_message(self):
        launched = {}
        def provider_command(settings, socket, run_dir, prompt=None):
            launched.update(settings)
            inner = 'exec -a codex ' + shlex.join([sys.executable, str(self.fixture), str(self.root / 'New-one.input'), '-', str(self.root), 'plain'])
            return ['bash', '-c', inner]
        with patch('agent_launch.provider_command', side_effect=provider_command), \
                patch('agent_launch.validate_model_settings', return_value={}):
            outside = self.text('start_session', {'name': 'X', 'workspace': '/etc', 'first_message': 'hi', 'provider': 'codex'}, error=True)
            self.assertIn('Nothing was started', outside)
            duplicate = self.text('start_session', {'name': 'notes', 'workspace': 'demo', 'first_message': 'hi', 'provider': 'codex'}, error=True)
            self.assertIn('already exists', duplicate)
            self.assertEqual(launched, {})
            message = 'Summarise the demo folder. Café ✓'
            text = self.text('start_session', {'name': 'New one', 'workspace': 'demo', 'first_message': message, 'provider': 'codex'})
        self.assertIn('Started New one (codex) in ' + str((self.workspaces / 'demo').resolve()), text)
        self.assertIn('First message submitted, not done', text)
        self.assertEqual(launched['cwd'], str((self.workspaces / 'demo').resolve()))
        self.assertEqual((launched['model'], launched['effort']), ('test-model', 'high'))
        self.assertIn(message.encode(), self.typed('New-one'))
        self.assertIn('New one', self.text('list_sessions'))
        phases = [r['phase'] for r in self.records('start_session')]
        self.assertEqual(phases, ['attempt', 'launched', 'attempt', 'result'])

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

    def test_plain_numbered_lists_are_not_prompts(self):
        self.assertIsNone(voice_mcp.find_prompt('Plan:\n1. Build\n2. Test\n\n❯ \n? for shortcuts'))
        self.assertIsNone(voice_mcp.find_prompt('Pick:\n❯ 1. Build\n  2. Test\n'))
