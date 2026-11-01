import copy
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).parent
SCRATCH = Path('/home/logan/.codex/scratch/jev-workspace-build-20261101')


def target(letter, identity=None):
    return {'tab': '@' + letter, 'pane': '%' + letter, 'identity': identity or letter + ':original'}


def version(letter, number=1, app=False):
    key = letter + str(number)
    value = {'id': key, 'number': number, 'created_at': f'2026-11-01T12:{number:02}:00Z',
             'byte_size': 1000, 'entrypoint': 'index.html', 'source': {'provider': 'synthetic', 'pane': '%' + letter},
             'content_url': f'/api/visual/content?workspace=w{letter}&version={key}',
             'preview_url': f'/visual-preview/{key}/index.html'}
    if app:
        value['mcp_app'] = {'resource': {'uri': f'ui://jevdesk/w{letter}/{key}/index.html', 'mimeType': 'text/html;profile=mcp-app',
                                        '_meta': {'ui': {'csp': {'connectDomains': [], 'resourceDomains': []}}}},
                            'data_url': f'/api/visual/app?workspace=w{letter}&version={key}'}
    return value


class Fixture:
    def __init__(self):
        self.state = {'tabs': [], 'request_results': []}
        self.workspaces = {}
        self.requests = []
        self.delivery = 'submitted'
        self.drop_response = False
        for letter, name in [('a', 'Synthetic · Research'), ('b', 'Synthetic · Review')]:
            pane = {'id': '%' + letter, 'identity': letter + ':original', 'agent': True,
                    'thread_id': 'synthetic-' + letter, 'number': 1, 'provider': 'synthetic',
                    'activity': {'state': 'ready', 'turn_id': 'turn-' + letter}}
            self.state['tabs'].append({'id': '@' + letter, 'name': name, 'workspace_id': 'w' + letter, 'panes': [pane]})
            self.workspaces['@' + letter] = {'workspace_id': 'w' + letter, 'tab': '@' + letter, 'live': None,
                                          'creations': [{'id': 'c' + letter, 'title': 'Synthetic notes ' + letter.upper(),
                                                         'kind': 'html', 'versions': [version(letter)]}]}
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), self.handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = 'http://127.0.0.1:' + str(self.server.server_port)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def handler(self):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, body, mime='application/json', status=200):
                data = json.dumps(body).encode() if mime == 'application/json' else body.encode() if isinstance(body, str) else body
                self.send_response(status)
                self.send_header('Content-Type', mime)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Content-Security-Policy', "frame-src 'self' blob:; frame-ancestors 'none'")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                parsed = urlsplit(self.path)
                query = parse_qs(parsed.query)
                if parsed.path == '/api/state':
                    return self.reply(fixture.state)
                if parsed.path == '/api/visual/workspace':
                    return self.reply(fixture.workspaces[query['tab'][0]])
                if parsed.path in ['/api/browser/state', '/api/apps/state']:
                    return self.reply({'pages': [], 'profiles': [], 'apps': []})
                if parsed.path == '/api/visual/content':
                    key = query['version'][0]
                    is_app = any(v.get('mcp_app') for w in fixture.workspaces.values() for c in w['creations'] for v in c['versions'] if v['id'] == key)
                    body = f'<html><head><style>body{{font:15px/1.6 system-ui;color:#24392d;padding:20px}}h1{{font-size:24px}}input{{padding:8px;border:1px solid #b8cbbc;border-radius:4px;width:90%}}</style></head><body><h1>Saved revision {key}</h1><p id="selectable">Exact selected evidence for {key}</p><label>Local note <input id="widget" value="initial"></label><details><summary>Supporting detail</summary><p>Immutable evidence remains available.</p></details><div style="height:700px"></div><p>End of saved revision</p>'
                    if is_app:
                        body += '<p id="connected"></p><p id="input-result"></p><p id="tool-result"></p><p id="context-result"></p><button id="forbidden">Try unsupported tool</button><p id="denied"></p><script>' + (ROOT / 'test-fixtures/workspace/mcp-app.js').read_text() + '</script>'
                    return self.reply(body + '</body></html>', 'text/html')
                if parsed.path == '/api/visual/app':
                    key = query['version'][0]
                    v = next(v for w in fixture.workspaces.values() for c in w['creations'] for v in c['versions'] if v['id'] == key)
                    return self.reply({'resource': v['mcp_app']['resource'], 'tool_input': {'arguments': {'fixture': key}},
                                       'tool_result': {'content': [{'type': 'text', 'text': 'Synthetic app'}], 'structuredContent': {'revision': key}}})
                path = ROOT / ('workspace.html' if parsed.path in ['/workspace', '/workspace.html'] else parsed.path.lstrip('/'))
                allowed = ['workspace.html', 'workspace.js', 'workspace.css', 'mcp-app-host.js', 'visual-workspace.js', 'visual-workspace.css', 'visual-readers.js', 'managed-browser.js', 'terminal.js']
                if path.name in allowed or parsed.path in ['/vendor/marked.min.js', '/vendor/purify.min.js', '/vendor/ext-apps-host.js']:
                    return self.reply(path.read_bytes(), 'text/html' if path.suffix == '.html' else 'text/css' if path.suffix == '.css' else 'text/javascript')
                self.reply({'error': 'Not found'}, status=404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if self.path == '/api/history':
                    items = [{'id': 'message-' + body['pane'], 'type': 'agentMessage', 'text': 'Original reply for **' + body['identity'] + '**.\n\n' + ('Evidence line.\n\n' * 18)}]
                    return self.reply({'identity': body['identity'], 'turns': [{'id': 'history-' + body['pane'], 'status': 'completed', 'items': items}], 'before': None})
                if self.path == '/api/request':
                    fixture.requests.append(copy.deepcopy(body))
                    if fixture.drop_response:
                        self.close_connection = True
                        return
                    valid = any(body['capture_target'] == target(pane['id'][1:], pane['identity']) for tab in fixture.state['tabs'] for pane in tab['panes'])
                    receipt = {'request_id': body['request_id'], 'delivery': fixture.delivery if valid else 'not_attempted', 'outcome': 'ok' if valid else 'error', 'error': None if valid else 'Identity changed'}
                    fixture.state['request_results'].append(receipt)
                    return self.reply(receipt)
                self.reply({'error': 'Unsupported'}, status=404)

        return Handler


class WorkspaceBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.fixture = Fixture()
        self.context = self.browser.new_context(viewport={'width': 1440, 'height': 1000})
        self.page = self.context.new_page()
        self.page.set_default_timeout(7000)
        self.errors = []
        self.page.on('pageerror', lambda error: self.errors.append(str(error)))

    def tearDown(self):
        self.context.close()
        self.fixture.close()
        self.assertEqual(self.errors, [])

    def open(self):
        self.page.goto(self.fixture.url + '/workspace')
        self.page.wait_for_function('sessionWorkspace.panes.every(p => p.visual.readerFrame && p.history?.loaded)')
        for index in range(2):
            self.page.frame_locator(f'[data-slot="{index}"] iframe').locator('#widget').wait_for()

    def pane(self, index):
        return self.page.locator(f'[data-slot="{index}"]')

    def refresh(self):
        self.page.evaluate('async () => { await sessionWorkspace.refresh(); await Promise.all(sessionWorkspace.panes.map(p => p.visual.refresh(true))); }')

    def test_independent_pinned_views_drafts_selection_switch_and_reload(self):
        self.open()
        self.assertEqual(self.page.evaluate('new Set([...document.querySelectorAll("[id]")].map(n => n.id)).size === document.querySelectorAll("[id]").length'), True)
        self.pane(0).locator('.pane-draft').fill('Exact question A')
        self.pane(1).locator('.pane-draft').fill('Independent question B')
        first = self.page.frame_locator('[data-slot="0"] iframe')
        first.locator('#widget').fill('keep this local state')
        first.locator('#selectable').evaluate('(node) => { const range = document.createRange(); range.selectNodeContents(node); const selection = getSelection(); selection.removeAllRanges(); selection.addRange(range); }')
        self.pane(0).locator('.ask-selection').click()
        expect(self.pane(0).locator('.selection-context')).to_contain_text('Exact selected evidence for a1')
        self.fixture.workspaces['@a']['creations'][0]['versions'].insert(0, version('a', 2))
        self.refresh()
        expect(self.pane(0).locator('.new-visual')).to_contain_text('new')
        self.assertEqual(self.page.evaluate('sessionWorkspace.panes[0].visual.reference().version_id'), 'a1')
        expect(first.locator('#widget')).to_have_value('keep this local state')
        expect(self.page.frame_locator('[data-slot="1"] iframe').locator('#widget')).to_have_value('initial')
        self.assertEqual(self.page.evaluate('sessionWorkspace.panes[1].visual.reference().version_id'), 'b1')
        self.pane(0).locator('.session-picker').select_option(json.dumps(target('b'), separators=(',', ':')))
        expect(self.pane(0).locator('.pane-draft')).to_have_value('')
        self.pane(0).locator('.session-picker').select_option(json.dumps(target('a'), separators=(',', ':')))
        expect(self.pane(0).locator('.pane-draft')).to_have_value('Exact question A')
        self.page.wait_for_timeout(150)
        self.page.reload()
        self.page.wait_for_function('sessionWorkspace.panes.every(p => p.visual.readerFrame && p.history?.loaded)')
        expect(self.pane(0).locator('.pane-draft')).to_have_value('Exact question A')
        expect(self.pane(1).locator('.pane-draft')).to_have_value('Independent question B')
        self.assertEqual(self.page.evaluate('sessionWorkspace.panes[0].visual.reference().version_id'), 'a1')
        expect(self.page.frame_locator('[data-slot="0"] iframe').locator('#widget')).to_have_value('keep this local state')
        self.pane(0).locator('.send-message').click()
        expect(self.pane(0).locator('.send-status')).to_contain_text('Input submitted')
        self.assertEqual(len(self.fixture.requests), 1)
        sent = self.fixture.requests[0]
        self.assertEqual(sent['request'], 'Exact question A')
        self.assertEqual(sent['capture_target'], target('a'))
        self.assertEqual(sent['visual_reference']['version_id'], 'a1')
        self.assertEqual(sent['visual_reference']['selection'], {'kind': 'text', 'value': 'Exact selected evidence for a1', 'version_id': 'a1'})
        expect(self.pane(1).locator('.pane-draft')).to_have_value('Independent question B')
        self.page.reload()
        self.page.wait_for_function('sessionWorkspace.online')
        self.assertEqual(len(self.fixture.requests), 1)

    def test_draft_captures_absence_of_reference_before_late_publication(self):
        self.fixture.workspaces['@a']['creations'] = []
        self.page.goto(self.fixture.url + '/workspace')
        self.page.wait_for_function('sessionWorkspace.panes[0].visual.workspace && sessionWorkspace.panes[0].history?.loaded')
        self.pane(0).locator('.pane-draft').fill('Plain original question')
        self.fixture.workspaces['@a']['creations'] = [{'id':'ca', 'title':'Later artifact', 'kind':'html', 'versions':[version('a')]}]
        self.refresh()
        self.page.wait_for_function('sessionWorkspace.panes[0].visual.reference()?.version_id === "a1"')
        self.pane(0).locator('.send-message').click()
        expect(self.pane(0).locator('.send-status')).to_contain_text('Input submitted')
        self.assertNotIn('visual_reference', self.fixture.requests[0])

    def test_status_tint_never_selects_or_reorders_panes(self):
        self.open()
        self.pane(1).locator('.pane-draft').fill('Keep focus here')
        self.fixture.state['tabs'][0]['panes'][0]['activity'] = {'state':'working', 'turn_id':'new-turn'}
        self.refresh()
        self.fixture.state['tabs'][0]['panes'][0]['activity']['state'] = 'ready'
        self.refresh()
        expect(self.pane(0)).to_have_class('session-pane has-reply')
        expect(self.pane(1)).to_have_class('session-pane selected')
        self.assertEqual(self.page.evaluate('document.activeElement.className'), 'pane-draft')
        self.assertEqual(self.page.locator('.session-pane').first.get_attribute('data-slot'), '0')

    def test_interactive_sandbox_blocks_parent_and_network_access(self):
        self.open()
        frame = self.page.frame_locator('[data-slot="0"] iframe')
        result = frame.locator('body').evaluate("async () => { let parentBlocked = false, networkBlocked = false; try { parent.document.body; } catch { parentBlocked = true; } try { await fetch('/api/state'); } catch { networkBlocked = true; } return {parentBlocked,networkBlocked}; }")
        self.assertEqual(result, {'parentBlocked': True, 'networkBlocked': True})
        self.assertEqual(self.pane(0).locator('iframe').get_attribute('sandbox'), 'allow-scripts')
        self.assertEqual(self.fixture.requests, [])

    def test_identity_replacement_holds_original_draft_across_refresh(self):
        self.open()
        self.pane(0).locator('.pane-draft').fill('Keep original recipient')
        self.fixture.state['tabs'][0]['panes'][0]['identity'] = 'a:replacement'
        self.refresh()
        expect(self.pane(0).locator('.recipient')).to_contain_text('Held')
        expect(self.pane(0).locator('.send-message')).to_be_disabled()
        self.page.evaluate('sessionWorkspace.panes[0].send()')
        self.page.reload()
        self.page.wait_for_function('sessionWorkspace.online')
        expect(self.pane(0).locator('.pane-draft')).to_have_value('Keep original recipient')
        expect(self.pane(0).locator('.send-message')).to_be_disabled()
        self.pane(0).locator('.review-target').click()
        expect(self.pane(0).locator('.pane-draft')).to_have_value('')
        self.assertEqual(self.page.evaluate('Object.values(sessionWorkspace.panes[0].saved.sessions).find(s => s.draft === "Keep original recipient").draftTarget.identity'), 'a:original')
        self.pane(0).locator('.session-picker').select_option(json.dumps(target('a'), separators=(',', ':')))
        expect(self.pane(0).locator('.pane-draft')).to_have_value('Keep original recipient')
        expect(self.pane(0).locator('.send-message')).to_be_disabled()
        self.assertEqual(self.fixture.requests, [])

    def test_uncertain_send_never_replays_and_new_draft_is_explicit(self):
        self.open()
        self.fixture.drop_response = True
        self.pane(0).locator('.pane-draft').fill('Uncertain exact words')
        self.pane(0).locator('.send-message').click()
        expect(self.pane(0).locator('.send-status')).to_contain_text('Delivery uncertain')
        self.page.evaluate('sessionWorkspace.panes[0].send()')
        self.page.reload()
        self.page.wait_for_function('sessionWorkspace.online')
        expect(self.pane(0).locator('.pane-draft')).to_have_value('Uncertain exact words')
        expect(self.pane(0).locator('.send-message')).to_be_disabled()
        self.assertEqual(len(self.fixture.requests), 1)
        self.pane(0).locator('.new-message').click()
        expect(self.pane(0).locator('.pane-draft')).to_have_value('')
        self.assertEqual(len(self.fixture.requests), 1)

    def test_cross_frame_forgery_and_old_version_selection_are_rejected(self):
        self.open()
        self.page.evaluate('''() => {
          const [a,b] = sessionWorkspace.panes;
          a.visual.selectionRequest = {id:'forged-request', resolve:() => window.forgedAccepted = true};
          const data = {type:'jev-reader-selection', token:a.visual.readerToken, version:'a1', request:'forged-request', selection:{kind:'text',value:'forged',version_id:'a1'}};
          dispatchEvent(new MessageEvent('message', {source:b.visual.readerFrame.contentWindow, data}));
          dispatchEvent(new MessageEvent('message', {source:a.visual.readerFrame.contentWindow, data:{...data, token:'wrong'}}));
          dispatchEvent(new MessageEvent('message', {source:a.visual.readerFrame.contentWindow, data:{...data, version:'old'}}));
        }''')
        self.assertFalse(self.page.evaluate('!!window.forgedAccepted'))
        expect(self.pane(0).locator('.selection-context')).to_be_hidden()
        self.assertEqual(self.fixture.requests, [])

    def test_official_mcp_app_context_requires_explicit_send_and_denies_tools(self):
        self.fixture.workspaces['@a']['creations'][0]['versions'] = [version('a', app=True)]
        self.open()
        frame = self.page.frame_locator('[data-slot="0"] iframe')
        expect(frame.locator('#connected')).to_have_text('Official SDK connected')
        expect(frame.locator('#input-result')).to_contain_text('"fixture":"a1"')
        expect(frame.locator('#tool-result')).to_contain_text('"revision":"a1"')
        frame.locator('#widget').fill('Chosen local value')
        expect(frame.locator('#context-result')).to_have_text('Context saved')
        self.assertEqual(self.fixture.requests, [])
        frame.locator('#forbidden').click()
        expect(frame.locator('#denied')).to_have_text('Unsupported')
        self.pane(0).locator('.pane-draft').fill('Explain this choice')
        self.pane(0).locator('.ask-selection').click()
        expect(self.pane(0).locator('.selection-context')).to_contain_text('Chosen local value')
        self.pane(0).locator('.send-message').click()
        expect(self.pane(0).locator('.send-status')).to_contain_text('Input submitted')
        self.assertEqual(self.fixture.requests[0]['visual_reference']['selection'], {'kind':'app_context', 'value':'{"chosen":"Chosen local value"}', 'version_id':'a1'})

    def test_desktop_mobile_layout_scroll_ratio_and_screenshot(self):
        self.open()
        self.pane(0).locator('.pane-draft').fill('Draft for the left conversation')
        self.pane(1).locator('.pane-draft').fill('Independent draft on the right')
        self.pane(0).locator('.history-view').evaluate('(node) => node.scrollTop = 120')
        first = self.page.frame_locator('[data-slot="0"] iframe')
        first.locator('#widget').fill('Retained local note')
        first.locator('#selectable').evaluate('() => scrollTo(0, 90)')
        self.page.wait_for_timeout(200)
        self.page.locator('.pane-divider').focus()
        self.page.keyboard.press('ArrowLeft')
        self.page.reload()
        self.page.wait_for_function('sessionWorkspace.panes.every(p => p.history?.loaded && p.visual.readerFrame)')
        self.assertEqual(self.page.evaluate('sessionWorkspace.saved.ratio'), .45)
        self.assertAlmostEqual(self.pane(0).locator('.history-view').evaluate('(node) => node.scrollTop'), 120, delta=5)
        self.page.wait_for_timeout(150)
        self.assertAlmostEqual(self.page.frame_locator('[data-slot="0"] iframe').locator('body').evaluate('() => scrollY'), 90, delta=5)
        self.assertFalse(self.page.evaluate('document.documentElement.scrollWidth > innerWidth'))
        for index in range(2):
            expect(self.pane(index).locator('.pane-draft')).to_be_visible()
            self.assertFalse(self.pane(index).evaluate('(node) => node.scrollWidth > node.clientWidth'))
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(SCRATCH / 'workspace-desktop.png'), full_page=True)
        self.page.set_viewport_size({'width':390, 'height':844})
        self.assertFalse(self.page.evaluate('document.documentElement.scrollWidth > innerWidth'))
        for index in range(2):
            self.assertFalse(self.pane(index).evaluate('(node) => node.scrollWidth > node.clientWidth'))
        self.page.screenshot(path=str(SCRATCH / 'workspace-mobile.png'), full_page=True)


if __name__ == '__main__':
    unittest.main()
