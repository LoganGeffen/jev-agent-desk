import json
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from test_visual_integration import VisualHttpFixture


class SessionWorkspaceFlowTests(VisualHttpFixture):
    def setUp(self):
        super().setUp()
        history = patch('codex_actions.thread_read', side_effect=lambda thread, **kwargs: self.history(thread))
        history.start()
        self.addCleanup(history.stop)

    def test_script_supplied_context_is_reviewed_and_delivered_as_untrusted(self):
        self.register({'index.html': b'<p>Visible artifact</p><script>window.getSelection = () => ({toString: () => "Artifact-supplied words"});</script>'})
        target = {key: self.targets['Dog Data'][key] for key in ('tab', 'pane', 'identity')}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page()
                page.goto(self.url + '/workspace')
                pane = page.locator('.session-pane').first
                page.wait_for_function('target => sessionWorkspace.targets().some(t => JSON.stringify(t) === JSON.stringify(target))', arg=target)
                pane.locator('.session-picker').select_option(json.dumps(target, separators=(',', ':')))
                page.frame_locator('[data-slot="0"] iframe').locator('p').wait_for()
                pane.locator('.ask-selection').click()
                pane.locator('.selection-context').wait_for(state='visible')
                self.assertIn('Artifact context: Artifact-supplied words', pane.locator('.selection-context').inner_text())
                self.assertEqual(self.received('Dog Data'), b'')
                pane.locator('.pane-draft').fill('Discuss this context.')
                pane.locator('.send-message').click()
                page.wait_for_function('sessionWorkspace.panes[0].record.draft === ""')
                owner = self.app.validate_pane(target['tab'], target['pane'], target['identity'])
                [reference] = self.app.providers.context(owner)['references']
                self.assertTrue(reference['selection_untrusted'])
                self.assertEqual(reference['selection']['value'], 'Artifact-supplied words')
                self.assertEqual(reference['message'], 'Discuss this context.')
            finally:
                browser.close()

    def test_publish_select_send_revise_reload_with_two_real_http_panes(self):
        original = self.register({'dna.md': b'# DNA\n\nThe original strand remains the template.\n\nWhat makes copying directional?'}, kind='markdown')
        other = self.register({'lineage.md': b'# Lineage\n\nParent A and Parent B connect to Cultivar C.'}, kind='markdown', name='Controller')
        targets = [{key: self.targets[name][key] for key in ('tab', 'pane', 'identity')}
                   for name in ('Dog Data', 'Controller')]
        sent = []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page(viewport={'width': 1600, 'height': 1000})
                page.set_default_timeout(10000)
                page.on('request', lambda request: sent.append(request.post_data_json)
                        if request.url.endswith('/api/request') and request.method == 'POST' else None)
                page.goto(self.url + '/workspace')
                panes = page.locator('.session-pane')
                self.assertEqual(panes.count(), 2)
                for number, target in enumerate(targets):
                    picker = panes.nth(number).locator('.session-picker')
                    page.wait_for_function('target => sessionWorkspace.targets().some(t => JSON.stringify(t) === JSON.stringify(target))', arg=target)
                    picker.select_option(json.dumps(target, separators=(',', ':')))
                first, second = panes.nth(0), panes.nth(1)
                page.wait_for_function('sessionWorkspace.panes.every(p => p.history.loaded)')
                self.assertIn('Five of six samples passed', first.locator('.history-view').inner_text())
                paragraph = page.frame_locator('[data-slot="0"] .visual-preview iframe').locator('p').first
                paragraph.wait_for()
                paragraph.evaluate('element => { const range = document.createRange(); range.selectNodeContents(element); const selection = getSelection(); selection.removeAllRanges(); selection.addRange(range); }')
                first.locator('.ask-selection').click()
                first.locator('.selection-context').wait_for(state='visible')
                message = 'Explain this exact passage.\nKeep the two strands distinct.  '
                first.locator('.pane-draft').fill(message)
                second.locator('.pane-draft').fill('Keep this lineage draft while I read DNA.')
                first.locator('.send-message').click()
                page.wait_for_function('sessionWorkspace.panes[0].record.draft === ""')
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0]['request'], message)
                self.assertEqual(sent[0]['capture_target'], targets[0])
                self.assertEqual(sent[0]['visual_reference']['version_id'], original['version_id'])
                self.assertEqual(sent[0]['visual_reference']['selection']['value'], 'The original strand remains the template.')
                self.assertIn(message.replace('\n', '\r').encode(), self.received('Dog Data'))
                self.assertEqual(self.received('Controller'), b'')
                owner = self.app.validate_pane(targets[0]['tab'], targets[0]['pane'], targets[0]['identity'])
                context = self.app.providers.context(owner)
                self.assertEqual(context['references'][0]['message'], message)
                self.assertEqual(context['references'][0]['selection']['version_id'], original['version_id'])
                other_owner = self.app.validate_pane(targets[1]['tab'], targets[1]['pane'], targets[1]['identity'])
                self.assertEqual(self.app.providers.context(other_owner)['references'], [])
                revision = self.register({'dna.md': b'# DNA revision\n\nNew explanation to review.'}, kind='markdown', creation_id=original['creation_id'])
                page.evaluate('sessionWorkspace.panes[0].visual.lastRefresh = 0; sessionWorkspace.panes[0].visual.refresh()')
                page.wait_for_function('version => sessionWorkspace.panes[0].visual.workspace.creations.some(c => c.versions.some(v => v.id === version))', arg=revision['version_id'])
                self.assertEqual(page.evaluate('sessionWorkspace.panes[0].visual.reference().version_id'), original['version_id'])
                self.assertEqual(page.evaluate('sessionWorkspace.panes[1].visual.reference().version_id'), other['version_id'])
                page.reload()
                page.wait_for_function('sessionWorkspace.panes[0].visual.reference() !== null && sessionWorkspace.panes[1].visual.reference() !== null')
                self.assertEqual(page.evaluate('sessionWorkspace.panes[0].visual.reference().version_id'), original['version_id'])
                self.assertEqual(second.locator('.pane-draft').input_value(), 'Keep this lineage draft while I read DNA.')
                self.assertEqual(len(sent), 1)
                output = Path(__file__).parent / '.run' / 'workspace-proof'
                output.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(output / 'flow.png'), full_page=True)
            finally:
                browser.close()
