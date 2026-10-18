import base64
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from linked_files import local_links, publish_link


class LinkedFileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'draft.txt'
        self.path.write_text('saved draft')
        self.target = {'tab': '@1', 'pane': '%1', 'identity': 'exact'}
        self.app = SimpleNamespace(validate_pane=Mock(return_value={'workspace': str(self.root)}),
            conversation_history=Mock(), visual=SimpleNamespace(register=Mock(return_value={'version_id': 'v1'})))

    def publish(self, path=None):
        href = str(path or self.path)
        self.app.conversation_history.return_value = {'turns': [{'id': 'turn', 'items': [
            {'id': 'item', 'type': 'agentMessage', 'text': f'[Draft](<{href}>)'}]}]}
        return publish_link(self.app, self.target, href, 'turn', 'item')

    def test_click_snapshots_bytes_and_keeps_exact_target(self):
        self.assertEqual(self.publish(), {'version_id': 'v1'})
        body = self.app.visual.register.call_args.args[0]
        self.assertEqual(body['target'], self.target)
        self.assertEqual(base64.b64decode(body['files'][0]['data']), b'saved draft')
        receipt = body['receipt_key']
        self.publish()
        self.assertEqual(self.app.visual.register.call_args.args[0]['receipt_key'], receipt)
        self.path.write_text('changed')
        self.publish()
        self.assertNotEqual(self.app.visual.register.call_args.args[0]['receipt_key'], receipt)

    def test_legacy_workspace_output_can_be_opened_without_exposing_hidden_config(self):
        output = self.root / '.claude' / 'workspace' / 'hours' / 'draft.txt'
        output.parent.mkdir(parents=True)
        output.write_text('hours')
        with patch('linked_files.Path.home', return_value=self.root):
            self.publish(output)
            with self.assertRaises(ValueError):
                self.publish(self.root / '.claude' / 'settings.json')
        self.assertEqual(self.app.visual.register.call_count, 1)

    def test_export_outside_workspace_requires_configured_root(self):
        with tempfile.TemporaryDirectory() as directory:
            exports = Path(directory)
            png = exports / 'exploded.png'
            png.write_bytes(b'PNG fixture')
            with self.assertRaisesRegex(ValueError, 'outside'):
                self.publish(png)
            with patch.dict('os.environ', {'JEV_EXPORT_ROOTS': str(exports)}):
                self.publish(png)
                body = self.app.visual.register.call_args.args[0]
                self.assertEqual(body['kind'], 'image')
                self.assertEqual(base64.b64decode(body['files'][0]['data']), b'PNG fixture')
                with self.assertRaises(ValueError):
                    self.publish(exports / '.private' / 'image.png')
                link = exports / 'alias.png'
                link.symlink_to(png)
                with self.assertRaises(OSError):
                    self.publish(link)
            self.assertEqual(self.app.visual.register.call_count, 1)

    def test_stale_reply_does_not_read_or_publish(self):
        self.app.conversation_history.return_value = {'turns': []}
        with self.assertRaises(ValueError):
            publish_link(self.app, self.target, str(self.path), 'turn', 'item')
        self.app.visual.register.assert_not_called()

    def test_outside_hidden_credentials_and_symlink_are_rejected(self):
        for path in (Path('/etc/passwd'), self.root / '.env', self.root / 'token.txt', self.root / '../outside.txt'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.publish(path)
        link = self.root / 'alias.txt'
        link.symlink_to(self.path)
        with self.assertRaises(OSError):
            self.publish(link)
        self.app.visual.register.assert_not_called()

    def test_markdown_spaces_line_numbers_and_web_links(self):
        self.assertEqual(local_links('[a](</project/my file.txt>) [b](/project/code.txt:12) [c](https://example.com) ![image](/project/a.png)'),
                         {'/project/my file.txt': '/project/my file.txt', '/project/code.txt:12': '/project/code.txt'})


if __name__ == '__main__':
    unittest.main()
