import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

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


class VoiceMCPEndToEnd(DisposableDesk):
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

    def post(self, body, token=None, host='voice.example.test', method='POST'):
        headers = {'Host': host, 'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'}
        if token is not False:
            headers['Cf-Access-Jwt-Assertion'] = token or self.signer.token(self.issuer)
        data = json.dumps(body).encode() if method == 'POST' else None
        request = Request(f'http://127.0.0.1:{self.mcp.server_port}/', data=data, headers=headers, method=method)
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
        self.assertEqual({t['name'] for t in body['result']['tools']},
                         {'get_briefing', 'list_sessions', 'get_session_tail', 'send_to_session', 'ask_orchestrator', 'check_reply'})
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
