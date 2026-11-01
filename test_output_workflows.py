import json
import os
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from test_visual_integration import VisualHttpFixture

FIXTURES = Path(__file__).parent / 'test-fixtures' / 'output-workflows'
CASES = json.loads((FIXTURES / 'cases.json').read_text())
ARTIFACTS = Path(__file__).parent / '.run' / 'output-workflows' / os.environ.get('OUTPUT_WORKFLOW_RUN', 'current')


class OutputWorkflowTests(VisualHttpFixture):
    def setUp(self):
        super().setUp()
        history = patch('codex_actions.thread_read', side_effect=lambda thread, **kwargs: self.history(thread))
        history.start()
        self.addCleanup(history.stop)
        self.playwright = sync_playwright().start()
        self.addCleanup(self.playwright.stop)
        self.browser = self.playwright.chromium.launch()
        self.addCleanup(self.browser.close)
        ARTIFACTS.mkdir(parents=True, exist_ok=True)

    def open_case(self, case, content=None):
        original = self.register({case['file']: content if content is not None else (FIXTURES / case['file']).read_bytes()}, kind=case['kind'], title=case['title'])
        other = self.register({'other.md': b'# Independent output\n\nKeep this separate.'}, kind='markdown', name='Controller')
        page = self.browser.new_page(viewport={'width': 1440, 'height': 1000})
        page.set_default_timeout(7000)
        page.goto(self.url + '/workspace')
        targets = [{key: self.targets[name][key] for key in ('tab', 'pane', 'identity')} for name in ('Dog Data', 'Controller')]
        for index, target in enumerate(targets):
            page.wait_for_function('target => sessionWorkspace.targets().some(t => JSON.stringify(t) === JSON.stringify(target))', arg=target)
            page.locator(f'[data-slot="{index}"] .session-picker').select_option(json.dumps(target, separators=(',', ':')))
        page.wait_for_function('sessionWorkspace.panes.every(p => p.history?.loaded && p.visual.reference())')
        frame = page.frame_locator('[data-slot="0"] iframe')
        if case['kind'] in ('html', 'markdown'):
            frame.locator(case['selector']).wait_for()
        return page, frame, original, other, targets

    def test_historical_outputs_continue_in_exact_session_and_revision(self):
        results = []
        for case in (c for c in CASES if c['kind'] in ('html', 'markdown')):
            with self.subTest(case=case['id']):
                page, frame, original, other, targets = self.open_case(case)
                result = {'case': case['id'], 'source': case['source'], 'status': 'failed', 'checks': []}
                results.append(result)
                try:
                    received_before = self.received('Dog Data')
                    pane = page.locator('[data-slot="0"]')
                    right = page.locator('[data-slot="1"]')
                    selected = frame.locator(case['selector']).inner_text().strip()
                    frame.locator(case['selector']).evaluate('node => { const r = document.createRange(); r.selectNodeContents(node); getSelection().removeAllRanges(); getSelection().addRange(r); }')
                    pane.locator('.ask-selection').click()
                    expect(pane.locator('.selection-context')).to_contain_text(selected)
                    self.assertEqual(self.received('Dog Data'), received_before)
                    result['checks'].append('selection requires explicit send')
                    message = 'Explain this exact part.\nPreserve the distinction.  '
                    pane.locator('.pane-draft').fill(message)
                    right.locator('.pane-draft').fill('Independent unsent question')
                    revision = self.register({case['file']: (FIXTURES / case['file']).read_bytes()}, kind=case['kind'], creation_id=original['creation_id'])
                    page.evaluate('sessionWorkspace.panes[0].visual.lastRefresh = 0; sessionWorkspace.panes[0].visual.refresh()')
                    page.wait_for_function('id => sessionWorkspace.panes[0].visual.workspace.creations.some(c => c.versions.some(v => v.id === id))', arg=revision['version_id'])
                    self.assertEqual(page.evaluate('sessionWorkspace.panes[0].visual.reference().version_id'), original['version_id'])
                    result['checks'].append('late revision does not replace reading or captured context')
                    for width, height in [(1440, 1000), (390, 844)]:
                        page.set_viewport_size({'width': width, 'height': height})
                        page.screenshot(path=str(ARTIFACTS / f'{case["id"]}-{width}.png'), full_page=True)
                        overflow = pane.evaluate('(n) => [...n.querySelectorAll("*")].filter(e => e.getBoundingClientRect().right > n.getBoundingClientRect().right + 1).map(e => ({tag:e.tagName, cls:e.className, width:e.getBoundingClientRect().width})).slice(0,12)')
                        result.setdefault('layout', {})[str(width)] = overflow
                        self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth'))
                        self.assertFalse(pane.evaluate('n => n.scrollWidth > n.clientWidth'))
                        self.assertFalse(frame.locator('html').evaluate('n => n.scrollWidth > innerWidth'))
                        page.screenshot(path=str(ARTIFACTS / f'{case["id"]}-{width}.png'), full_page=True)
                    result['checks'].append('desktop/mobile document stays within pane')
                    page.reload()
                    expect(pane.locator('.pane-draft')).to_have_value(message)
                    expect(right.locator('.pane-draft')).to_have_value('Independent unsent question')
                    page.wait_for_function('sessionWorkspace.panes.every(p => p.visual.reference())')
                    self.assertEqual(page.evaluate('sessionWorkspace.panes[0].visual.reference().version_id'), original['version_id'])
                    self.assertEqual(page.evaluate('sessionWorkspace.panes[1].visual.reference().version_id'), other['version_id'])
                    result['checks'].append('draft, exact selection and pinned version survive reload')
                    pane.locator('.send-message').click()
                    page.wait_for_function('sessionWorkspace.panes[0].record.draft === ""')
                    owner = self.app.validate_pane(targets[0]['tab'], targets[0]['pane'], targets[0]['identity'])
                    reference = self.app.providers.context(owner)['references'][0]
                    self.assertEqual(reference['message'], message)
                    self.assertEqual(reference['version_id'], original['version_id'])
                    self.assertEqual(reference['selection']['value'], selected)
                    self.assertTrue(reference['selection_untrusted'])
                    self.assertEqual(self.received('Controller'), b'')
                    result['checks'].append('real HTTP and disposable tmux deliver exact message/context only to captured recipient')
                    result['status'] = 'passed'
                finally:
                    page.close()
                    (ARTIFACTS / 'results.json').write_text(json.dumps({'scope': 'Real HTTP and disposable tmux; synthetic providers and sanitized outputs. No real model or teaching-quality proof.', 'cases': results}, indent=2) + '\n')

    def test_lesson_navigation_and_scientific_notation(self):
        page, frame, *_ = self.open_case(next(c for c in CASES if c['id'] == 'lesson'))
        page.screenshot(path=str(ARTIFACTS / 'lesson-semantics.png'), full_page=True)
        expect(frame.locator('sup')).to_have_text('3')
        expect(frame.locator('sub')).to_have_text('i')
        expect(frame.get_by_role('link', name='Jump to capture')).to_have_attribute('href', '#capture')
        frame.get_by_role('link', name='Jump to capture').click()
        expect(frame.locator('#capture')).to_have_text('Capture')
        page.locator('[data-slot="0"] [data-reader=source]').click()
        expect(page.locator('[data-slot="0"] .visual-preview pre')).to_have_text((FIXTURES / 'lesson.md').read_text())

    def test_task_completion_is_visible_and_read_only(self):
        page, frame, *_ = self.open_case(next(c for c in CASES if c['id'] == 'tasks'))
        page.screenshot(path=str(ARTIFACTS / 'task-semantics.png'), full_page=True)
        boxes = frame.locator('input[type=checkbox]')
        expect(boxes).to_have_count(3)
        expect(boxes.nth(0)).to_be_checked()
        expect(boxes.nth(1)).not_to_be_checked()
        for box in boxes.all():
            expect(box).to_be_disabled()

    def test_quiz_and_figure_notes_survive_session_switch_and_reload(self):
        for case_id, control, value in [('quiz', '#reason', 'Explain why washing is distinct.'), ('lineage', '#note', 'Make the incompatible marker clearer.')]:
            with self.subTest(case=case_id):
                page, frame, original, _, targets = self.open_case(next(c for c in CASES if c['id'] == case_id))
                frame.locator(control).fill(value)
                if case_id == 'quiz':
                    frame.locator('#answer').select_option('Washing')
                frame.locator('summary').click()
                page.wait_for_function('sessionWorkspace.panes[0].visual.readingPreference().fields?.some(f => f.open)')
                picker = page.locator('[data-slot="0"] .session-picker')
                picker.select_option(json.dumps(targets[1], separators=(',', ':')))
                picker.select_option(json.dumps(targets[0], separators=(',', ':')))
                expect(frame.locator(control)).to_have_value(value)
                page.reload()
                expect(frame.locator(control)).to_have_value(value)
                expect(frame.locator('details')).to_have_attribute('open', '')
                if case_id == 'quiz':
                    expect(frame.locator('#answer')).to_have_value('Washing')
                self.assertEqual(page.evaluate('sessionWorkspace.panes[0].visual.reference().version_id'), original['version_id'])
                self.assertEqual(self.received('Dog Data'), b'')
                page.close()

    def test_recorded_teaching_clip_can_be_played_and_revisited(self):
        import base64
        recorder = self.browser.new_page()
        encoded = recorder.evaluate("""async () => {
          const canvas = document.createElement('canvas'); canvas.width = 320; canvas.height = 180;
          const context = canvas.getContext('2d');
          const stream = canvas.captureStream(10), parts = [];
          const recorder = new MediaRecorder(stream, {mimeType:'video/webm;codecs=vp8'});
          const stopped = new Promise(resolve => recorder.onstop = resolve);
          recorder.ondataavailable = event => parts.push(event.data);
          recorder.start();
          for (let i=0; i<10; i++) {
            context.fillStyle = '#edf5ef'; context.fillRect(0,0,320,180);
            context.fillStyle = '#23392c'; context.font = '20px sans-serif';
            context.fillText('Synthetic teaching frame ' + i, 20, 90);
            await new Promise(resolve => setTimeout(resolve,100));
          }
          recorder.stop(); await stopped; stream.getTracks().forEach(track => track.stop());
          return btoa(String.fromCharCode(...new Uint8Array(await new Blob(parts).arrayBuffer())));
        }""")
        recorder.close()
        case = next(c for c in CASES if c['id'] == 'video')
        page, _, original, _, targets = self.open_case(case, base64.b64decode(encoded))
        pane = page.locator('[data-slot="0"]')
        page.screenshot(path=str(ARTIFACTS / 'video.png'), full_page=True)
        video = pane.locator('video')
        expect(video).to_be_visible()
        page.wait_for_function('document.querySelector("video")?.readyState >= 2')
        self.assertTrue(video.evaluate('v => v.paused'))
        video.evaluate('v => v.play()')
        page.wait_for_function('document.querySelector("video").currentTime > 0.2')
        video.evaluate('v => v.pause()')
        position = video.evaluate('v => v.currentTime')
        pane.locator('.ask-selection').click()
        expect(pane.locator('.selection-context')).to_contain_text('Video position:')
        self.assertEqual(self.received('Dog Data'), b'')
        page.reload()
        page.wait_for_function('document.querySelector("video")?.readyState >= 2')
        self.assertTrue(video.evaluate('v => v.paused'))
        self.assertAlmostEqual(video.evaluate('v => v.currentTime'), position, delta=0.12)
        self.assertEqual(page.evaluate('sessionWorkspace.panes[0].visual.reference().version_id'), original['version_id'])
        video.evaluate('v => { window.previousVideo = v; }')
        pane.locator('.session-picker').select_option(json.dumps(targets[1], separators=(',', ':')))
        self.assertTrue(page.evaluate('previousVideo.paused'))
        pane.locator('.session-picker').select_option(json.dumps(targets[0], separators=(',', ':')))
        page.wait_for_function('document.querySelector("video")?.readyState >= 2')
        self.assertTrue(video.evaluate('v => v.paused'))
        self.assertAlmostEqual(video.evaluate('v => v.currentTime'), position, delta=0.12)
        pane.locator('.pane-draft').fill('Explain the step at this timestamp.')
        pane.locator('.send-message').click()
        page.wait_for_function('sessionWorkspace.panes[0].record.draft === ""')
        owner = self.app.validate_pane(targets[0]['tab'], targets[0]['pane'], targets[0]['identity'])
        reference = self.app.providers.context(owner)['references'][0]
        self.assertEqual(reference['version_id'], original['version_id'])
        self.assertIn('Video position:', reference['selection']['value'])
        self.assertEqual(self.received('Controller'), b'')
        page.screenshot(path=str(ARTIFACTS / 'video.png'), full_page=True)

    def test_markdown_keeps_task_status_without_active_inputs_or_scripts(self):
        case = dict(next(c for c in CASES if c['id'] == 'tasks'))
        payload = b"# Safety fixture\n\n- [x] Captured task\n\n<input type=text value=secret><input type=checkbox checked onclick=alert(1)><script>parent.compromised=true</script>\n\n[bad](javascript:alert(1))\n\n## Same\n\n## Same"
        case['selector'] = 'h1'
        page, frame, *_ = self.open_case(case, payload)
        expect(frame.locator('input[type=text]')).to_have_count(0)
        expect(frame.locator('input[type=checkbox]')).to_have_count(2)
        for box in frame.locator('input').all():
            expect(box).to_be_disabled()
            self.assertIsNone(box.get_attribute('onclick'))
        self.assertIsNone(frame.locator('a').get_attribute('href'))
        self.assertFalse(page.evaluate('!!window.compromised'))
        expect(frame.locator('#same')).to_have_text('Same')
        expect(frame.locator('#same-2')).to_have_text('Same')

    def test_expand_figure_keeps_other_session_draft_and_restores_preference(self):
        page, frame, original, other, targets = self.open_case(next(c for c in CASES if c['id'] == 'lineage'))
        pane = page.locator('[data-slot="0"]')
        right = page.locator('[data-slot="1"]')
        pane.locator('.pane-draft').fill('Keep my figure question')
        right.locator('.pane-draft').fill('Keep my other question')
        height = pane.locator('iframe').bounding_box()['height']
        pane.get_by_role('button', name='Expand output').click()
        expect(pane.locator('.conversation-column')).to_be_hidden()
        expect(right.locator('.conversation-column')).to_be_visible()
        self.assertGreater(pane.locator('iframe').bounding_box()['height'], height + 120)
        self.assertTrue(frame.locator('svg').evaluate('n => n.getBoundingClientRect().bottom <= innerHeight'))
        page.screenshot(path=str(ARTIFACTS / 'lineage-expanded.png'), full_page=True)
        page.reload()
        expect(pane.get_by_role('button', name='Show conversation')).to_be_visible()
        expect(pane.locator('.pane-draft')).to_have_value('Keep my figure question')
        expect(right.locator('.pane-draft')).to_have_value('Keep my other question')
        pane.locator('.session-picker').select_option(json.dumps(targets[1], separators=(',', ':')))
        expect(pane.locator('.conversation-column')).to_be_visible()
        pane.locator('.session-picker').select_option(json.dumps(targets[0], separators=(',', ':')))
        expect(pane.locator('.conversation-column')).to_be_hidden()
        pane.get_by_role('button', name='Show conversation').click()
        expect(pane.locator('.history-view')).to_contain_text('Five of six samples passed')
        self.assertEqual(self.received('Dog Data'), b'')

    def tearDown(self):
        import html
        cards = ''.join(f'<figure><a href="{p.name}"><img loading="lazy" src="{p.name}" alt="{html.escape(p.stem)}"></a><figcaption>{html.escape(p.stem)}</figcaption></figure>' for p in sorted(ARTIFACTS.glob('*.png')))
        (ARTIFACTS / 'index.html').write_text('<!doctype html><meta charset="utf-8"><title>Output workflow review</title><style>body{font:16px system-ui;margin:24px;background:#eef2ee;color:#23392c}main{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:20px}figure{margin:0}img{width:100%;max-height:800px;object-fit:contain;object-position:top;background:white}figcaption{padding:8px}</style><h1>Output workflow review</h1><p>Sanitized fixtures; real HTTP and disposable tmux; synthetic providers. Screenshots support visual review, not a teaching-quality score.</p><a href="results.json">Continuation results</a><main>' + cards + '</main>')
        super().tearDown()
