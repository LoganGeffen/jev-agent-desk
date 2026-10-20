import base64
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import json
import io
import wave
import os
from pathlib import Path
import unittest
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from test_conversation_browser import fixture_state

ROOT = Path(__file__).parent
EVIDENCE = Path(os.environ.get('JEV_PIXEL_EVIDENCE', ROOT / '.run' / 'pixel-tests'))


def pixel_state():
    state = fixture_state()
    state['groups'] = [{'id': 'studio', 'name': 'Studio'}, {'id': 'research', 'name': 'Research'}]
    state['voice'] = {'configured': True, 'websocket_url': 'wss://pixel.test/voice'}
    template = state['tabs'][0]
    state['tabs'] = []
    names = ['Workspace', 'Interface', 'Data pipeline', 'Release checks', 'Notes', 'Model runner', 'Literature', 'Experiment', 'Field notes']
    statuses = ['working', 'ready', 'needs_you', 'working', 'idle', 'stopped', 'failed', 'unknown', 'ready']
    for i, (name, status) in enumerate(zip(names, statuses)):
        letter = chr(ord('a') + i)
        tab = copy.deepcopy(template)
        tab.update(id='@' + letter, name=name, workspace_id='workspace-' + letter,
                   group_id='studio' if i < 6 else 'research', group='Studio' if i < 6 else 'Research', state=status)
        tab['panes'][0].update(id='%' + letter, identity=letter + ':original', thread_id=letter,
                              provider='claude' if i % 2 else 'codex', command='claude' if i % 2 else 'codex',
                              state=status, activity={'state': status}, conversation_history=True, terminal_ansi='Synthetic terminal')
        state['tabs'].append(tab)
    return state


class PixelWorkspaceBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(args=['--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream'])
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        class WorkletHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != '/microphone.js':
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/javascript')
                self.end_headers()
                self.wfile.write((ROOT / 'microphone.js').read_bytes())
            def log_message(self, *_):
                pass
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), WorkletHandler)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls.origin = 'http://127.0.0.1:' + str(cls.server.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join()
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.state = pixel_state()
        self.posts = []
        self.errors = []
        self.disconnected = False
        self.context = self.browser.new_context(viewport={'width': 1440, 'height': 900}, permissions=['microphone'])
        self.page = self.context.new_page()
        self.page.set_default_timeout(6000)
        self.page.on('pageerror', lambda error: self.errors.append(str(error)))
        self.page.route('**/*', self.route)
        def speech_socket(ws):
            if 'tts=' not in ws.url:
                ws.send(json.dumps({'message_type': 'session_started'}))
                return
            def receive(raw):
                message = json.loads(raw)
                if message.get('text'):
                    ws.send(json.dumps({'audio': base64.b64encode(bytes(320000)).decode()}))
                else:
                    ws.send(json.dumps({'isFinal': True}))
            ws.on_message(receive)
        self.page.route_web_socket('**/voice*', speech_socket)

    def tearDown(self):
        self.context.close()
        self.assertEqual(self.errors, [])

    def route(self, route):
        parsed = urlsplit(route.request.url)
        path, query = parsed.path, parse_qs(parsed.query)
        if route.request.method == 'POST':
            body = route.request.post_data_json
            self.posts.append((path, body))
            if path == '/api/speech':
                output = io.BytesIO()
                with wave.open(output, 'wb') as audio:
                    audio.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                    audio.writeframes(bytes(320000))
                return route.fulfill(body=output.getvalue(), content_type='audio/wav')
            if path == '/api/history':
                return route.fulfill(json={'identity': body['identity'], 'turns': [{'id': 't1', 'status': 'completed', 'items': [
                    {'type': 'userMessage', 'content': [{'type': 'text', 'text': 'Review the workspace and report what you find.'}]},
                    {'type': 'agentMessage', 'text': '## Workspace review\n\nThe selected conversation stays here while you explore the room.\n\n- Session identity checked\n- Original replies retained\n- Ready for your next message'}]}]})
            if path == '/api/request':
                receipt = {'timestamp': str(len(self.posts)), 'request_id': body['request_id'], 'outcome': 'ok', 'action': 'send_message', 'delivery': 'submitted', 'target': body['capture_target']['tab'], 'target_label': 'Synthetic session', 'execution': {'text': body['request']}}
                self.state['request_results'].append(receipt)
                return route.fulfill(json=receipt)
            if path == '/api/input':
                state = copy.deepcopy(self.state)
                state.update(selected=body['tab'], selected_pane=body['pane'])
                return route.fulfill(json=state)
            return route.fulfill(json={})
        if path == '/api/state':
            if self.disconnected:
                return route.fulfill(status=503, json={'error': 'Synthetic disconnection'})
            state = copy.deepcopy(self.state)
            state['selected'] = query.get('tab', [state['selected']])[0]
            state['selected_pane'] = query.get('pane', [state['selected'].replace('@', '%')])[0]
            return route.fulfill(json=state)
        if path == '/api/jarvis/state':
            return route.fulfill(json={'session_id': 'pixel-test', 'revision': 1, 'subject': None, 'turns': {}, 'requests': {}, 'drafts': {}, 'actions': {}, 'jobs': {}, 'playbacks': {}, 'clarifications': {}})
        if path == '/api/visual/workspace':
            return route.fulfill(json={'workspace_id': 'workspace-' + query['tab'][0][1:], 'tab': query['tab'][0], 'creations': [], 'live': None})
        if path == '/api/browser/state': return route.fulfill(json={'pages': [], 'profiles': []})
        if path == '/api/apps/state': return route.fulfill(json={'apps': []})
        file = ROOT / ('index.html' if path == '/' else path.lstrip('/'))
        if file.is_file() and (path == '/' or file.suffix in ('.js', '.css')):
            return route.fulfill(body=file.read_bytes(), content_type='text/html' if path == '/' else 'text/css' if file.suffix == '.css' else 'text/javascript')
        return route.fulfill(status=404, body='Not found')

    def open(self, mobile=False):
        if mobile: self.page.set_viewport_size({'width': 390, 'height': 844})
        self.page.goto(self.origin + '/?view=pixel')
        self.page.wait_for_function('pixel.connected && pixel.stations.size === 9')
        self.page.wait_for_selector('.history-turn', state='attached')

    def test_desktop_room_selection_controls_identity_and_disconnect(self):
        self.open()
        page = self.page
        self.assertEqual(page.locator('.pixel-zone h2').all_text_contents(), ['Studio', 'Research'])
        world = page.locator('.pixel-world').bounding_box()
        for station in page.locator('.pixel-station').all():
            box = station.bounding_box()
            self.assertGreaterEqual(box['y'], world['y'])
            self.assertLessEqual(box['y'] + box['height'], world['y'] + world['height'])
        page.screenshot(path=str(EVIDENCE / 'desktop.png'))
        positions = page.locator('.pixel-station').evaluate_all('(nodes) => nodes.map(n => [n.dataset.pane, n.getBoundingClientRect().x, n.getBoundingClientRect().y])')
        self.state['tabs'].reverse()
        self.state['tabs'][-1]['panes'][0]['state'] = 'ready'
        self.state['tabs'][-1]['panes'][0]['activity'] = {'state': 'ready'}
        page.wait_for_function('pixel.state.tabs[0].id === "@i"')
        self.assertEqual(positions, page.locator('.pixel-station').evaluate_all('(nodes) => nodes.map(n => [n.dataset.pane, n.getBoundingClientRect().x, n.getBoundingClientRect().y])'))
        page.locator('#pixel-search').fill('Interface')
        self.assertEqual(page.locator('.pixel-station:not(.pixel-dimmed)').count(), 1)
        page.locator('#pixel-search').fill('')
        page.locator('.pixel-station[data-pane="%b"]').click()
        page.wait_for_function('phoneTarget().pane === "%b" && inputMode === "direct"')
        page.locator('#phone-text').fill('Keep  this exact wording.\nSecond line.')
        page.locator('#phone-input [type=submit]').click()
        page.wait_for_function('!submitting && speechRecords.length === 1')
        sends = [body for path, body in self.posts if path == '/api/request']
        self.assertEqual(sends[0]['request'], 'Keep  this exact wording.\nSecond line.')
        self.assertEqual(sends[0]['capture_target'], {'tab': '@b', 'pane': '%b', 'identity': 'b:original'})
        page.locator('#voice-toggle').click()
        page.wait_for_function('voice.capture?.ready')
        page.evaluate('voice.committed("Synthetic spoken message."); voice.holdDraft()')
        page.locator('#phone-input [type=submit]').click()
        page.wait_for_function('!submitting && speechRecords.length === 2')
        self.assertEqual([body for path, body in self.posts if path == '/api/request'][-1]['source'], 'voice')
        page.locator('#phone-escape').click()
        page.wait_for_function('!submitting')
        escape = [body for path, body in self.posts if path == '/api/input'][-1]
        self.assertEqual(escape, {'tab': '@b', 'pane': '%b', 'identity': 'b:original', 'key': 'Escape'})
        count = len([body for path, body in self.posts if path == '/api/input'])
        page.evaluate('''() => {
          voice.presentReply('Exact original synthetic reply.');
          const player = voice.beginReadback(voice.stopReadback('test'));
          player.write('Exact original synthetic reply.'); player.end();
        }''')
        self.assertEqual(page.locator('#reply-original').text_content(), 'Exact original synthetic reply.')
        page.locator('#stop-readback').click()
        self.assertEqual(len([body for path, body in self.posts if path == '/api/input']), count)
        page.locator('#voice-toggle').click()
        page.wait_for_function('!voice.capture')
        page.locator('#phone-text').fill('Draft for original identity')
        page.evaluate('window.oldCharacter = document.querySelector(\'.pixel-station[data-pane="%b"]\')')
        next(tab for tab in self.state['tabs'] if tab['id'] == '@b')['panes'][0]['identity'] = 'b:replacement'
        page.wait_for_function('phoneTarget().identity === "b:replacement"')
        page.locator('.pixel-station[data-pane="%b"]').focus()
        page.keyboard.press('ArrowRight')
        self.assertEqual(page.evaluate('document.activeElement.dataset.pane'), '%c')
        page.evaluate('oldCharacter.click(); voice.finishDraft()')
        self.assertIn('session changed', page.locator('#pixel-message').inner_text().lower())
        self.assertEqual(len([body for path, body in self.posts if path == '/api/request']), 2)
        self.disconnected = True
        page.wait_for_function('!pixel.connected')
        self.assertEqual(page.locator('.pixel-station[data-status="offline"]').count(), 9)
        self.assertEqual(page.locator('.pixel-station:disabled').count(), 9)
        self.assertFalse(page.evaluate('''() => {
          document.getElementById('mode-jarvis').click();
          render(currentState);
          return pixel.connected;
        }'''))
        self.assertEqual(page.locator('.pixel-station:disabled').count(), 9)
        self.assertEqual(page.locator('.pixel-hands').first.evaluate('node => getComputedStyle(node).animationName'), 'none')
        page.screenshot(path=str(EVIDENCE / 'offline.png'))
        self.disconnected = False
        page.wait_for_function('pixel.connected')
        self.assertEqual(len([body for path, body in self.posts if path == '/api/request']), 2)
        (EVIDENCE / 'desktop-actions.json').write_text(json.dumps(self.posts, indent=2))

    def test_mobile_navigation_back_link_outputs_and_keyboard(self):
        self.open(mobile=True)
        page = self.page
        self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth'))
        world = page.locator('.pixel-world').bounding_box()
        for station in page.locator('.pixel-station').all():
            box = station.bounding_box()
            self.assertGreaterEqual(box['y'], world['y'])
            self.assertLessEqual(box['y'] + box['height'], world['y'] + world['height'])
            self.assertGreaterEqual(box['height'], 44)
        page.locator('.pixel-station[data-pane="%c"]').click()
        page.wait_for_function('phoneTarget().pane === "%c" && inputMode === "direct"')
        for selector in ('#voice-toggle', '#phone-escape', '#phone-input [type=submit]', '#pixel-toggle'):
            box = page.locator(selector).bounding_box()
            self.assertGreaterEqual(box['x'], 0)
            self.assertLessEqual(box['x'] + box['width'], 390)
            self.assertLessEqual(box['y'] + box['height'], 844)
        page.screenshot(path=str(EVIDENCE / 'mobile.png'))
        page.locator('#phone-text').fill('Retain my draft across views')
        page.locator('#pixel-toggle').click()
        expect(page.locator('#pixel-room')).to_be_hidden()
        self.assertNotIn('view=pixel', page.url)
        page.locator('#visual-toggle').click()
        expect(page.locator('#visual-workspace')).to_be_visible()
        page.locator('#conversation-toggle').click()
        expect(page.locator('.history-turn')).to_be_visible()
        page.locator('#pixel-toggle').click()
        expect(page.locator('#pixel-room')).to_be_visible()
        self.assertEqual(page.locator('#phone-text').input_value(), 'Retain my draft across views')
        page.reload()
        page.wait_for_function('pixel.connected')
        self.assertEqual(page.evaluate('phoneTarget().pane'), '%c')
        self.assertEqual(page.locator('#phone-text').input_value(), 'Retain my draft across views')
        page.locator('.pixel-station[data-pane="%a"]').focus()
        page.keyboard.press('ArrowRight')
        self.assertEqual(page.evaluate('document.activeElement.dataset.pane'), '%b')
        page.keyboard.press('Enter')
        page.wait_for_function('phoneTarget().pane === "%b"')
        page.emulate_media(reduced_motion='reduce')
        self.assertEqual(page.locator('.pixel-hands').first.evaluate('node => getComputedStyle(node).animationName'), 'none')
        page.set_viewport_size({'width': 320, 'height': 740})
        self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth'))
        (EVIDENCE / 'mobile-actions.json').write_text(json.dumps(self.posts, indent=2))

    def test_sixteen_workers_group_moves_and_unresolved_identity(self):
        for i in range(9, 16):
            tab = copy.deepcopy(self.state['tabs'][0])
            letter = chr(97 + i)
            tab.update(id='@' + letter, name='Worker ' + str(i + 1), workspace_id='workspace-' + letter)
            tab['panes'][0].update(id='%' + letter, identity=letter + ':original', thread_id=letter)
            self.state['tabs'].append(tab)
        for i, tab in enumerate(self.state['tabs']):
            tab.update(group_id='studio' if i < 8 else 'research', group='Studio' if i < 8 else 'Research')
        page = self.page
        page.goto(self.origin + '/?view=pixel')
        page.wait_for_function('pixel.stations.size === 16')
        world = page.locator('.pixel-world').bounding_box()
        for station in page.locator('.pixel-station').all():
            box = station.bounding_box()
            self.assertGreaterEqual(box['y'], world['y'])
            self.assertLessEqual(box['y'] + box['height'], world['y'] + world['height'])
        page.screenshot(path=str(EVIDENCE / 'desktop-16.png'))
        self.state['tabs'][0].update(group_id='research', group='Research')
        page.wait_for_function('document.querySelector(\'.pixel-station[data-pane="%a"]\').closest(".pixel-zone").querySelector("h2").textContent === "Research"')
        self.state['tabs'][0]['panes'][0].update(agent=False, thread_id=None, tracking='unresolved')
        page.wait_for_function('document.querySelector(\'.pixel-station[data-pane="%a"]\').dataset.status === "unresolved"')
        self.assertEqual(page.locator('.pixel-station[data-pane="%a"] .pixel-status').inner_text(), 'Identity unresolved')
        self.state['tabs'][0]['panes'][0].update(command='bash')
        page.wait_for_function('document.querySelector(\'.pixel-station[data-pane="%a"]\').dataset.status === "terminal"')
        self.assertEqual(page.locator('.pixel-station[data-pane="%a"] .pixel-person').evaluate('node => getComputedStyle(node).display'), 'none')

    def test_twelve_workers_fit_on_phone_and_desktop(self):
        for i in range(9, 12):
            tab = copy.deepcopy(self.state['tabs'][0])
            letter = chr(97 + i)
            tab.update(id='@' + letter, name='Worker ' + str(i + 1), workspace_id='workspace-' + letter,
                       group_id='research', group='Research')
            tab['panes'][0].update(id='%' + letter, identity=letter + ':original', thread_id=letter)
            self.state['tabs'].append(tab)
        for width, height, name in [(1440, 900, 'desktop-12'), (390, 844, 'mobile-12')]:
            self.page.set_viewport_size({'width': width, 'height': height})
            self.page.goto(self.origin + '/?view=pixel')
            self.page.wait_for_function('pixel.stations.size === 12')
            world = self.page.locator('.pixel-world').bounding_box()
            for station in self.page.locator('.pixel-station').all():
                box = station.bounding_box()
                self.assertGreaterEqual(box['y'], world['y'])
                self.assertLessEqual(box['y'] + box['height'], world['y'] + world['height'])
            self.assertFalse(self.page.evaluate('document.documentElement.scrollWidth > innerWidth'))
            self.page.screenshot(path=str(EVIDENCE / (name + '.png')))
