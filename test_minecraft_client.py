import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import minecraft_client as client


class MinecraftClientTests(unittest.TestCase):
    def test_windows_x64_selects_only_its_arguments(self):
        values = {'path': r'C:\Users\A name\game', 'width': '1280'}
        entries = [
            {'rules': [{'action': 'allow', 'os': {'name': 'osx'}}], 'value': '-XstartOnFirstThread'},
            {'rules': [{'action': 'allow', 'os': {'name': 'windows'}}], 'value': '${path}'},
            {'rules': [{'action': 'allow', 'os': {'arch': 'x86'}}], 'value': '-Xss1M'},
            {'rules': [{'action': 'allow', 'features': {'is_demo_user': True}}], 'value': '--demo'},
            {'rules': [{'action': 'allow', 'features': {'has_custom_resolution': True}}], 'value': ['--width', '${width}']},
        ]
        self.assertEqual(client.arguments(entries, values), [values['path'], '--width', '1280'])

    def test_unresolved_placeholder_fails_before_launch(self):
        with self.assertRaises(KeyError):
            client.arguments(['${authentication_that_was_not_provided}'], {})

    def test_argfile_quotes_spaces_backslashes_quotes_and_empty_values(self):
        self.assertEqual(client.argument_file([r'C:\A path\game', 'a"b', '', '@literal']),
                         '"C:\\\\A path\\\\game"\n"a\\"b"\n""\n"@literal"\n')
        with self.assertRaises(ValueError):
            client.argument_file(['safe\n-cp\nunsafe'])

    def test_instance_never_adopts_existing_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'world').write_text('existing work')
            with self.assertRaisesRegex(RuntimeError, 'nonempty'):
                client.instance_marker(root)
            self.assertEqual((root / 'world').read_text(), 'existing work')

    def test_instance_requires_matching_path_and_kind(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            owner = client.instance_marker(root)
            self.assertEqual(client.instance_marker(root), owner)
            owner['instance'] = '/some/other/instance'
            client.write_json(root / 'instance.json', owner)
            with self.assertRaisesRegex(RuntimeError, 'ownership mismatch'):
                client.instance_marker(root)

    def test_stop_rejects_wrong_owner_before_opening_socket(self):
        with patch.object(client, 'control', side_effect=RuntimeError('wrong owner')):
            with patch('websockets.sync.client.connect') as connect:
                with self.assertRaisesRegex(RuntimeError, 'wrong owner'):
                    client.stop(Path('/unused-instance'))
                connect.assert_not_called()

    def test_stop_of_exited_instance_does_not_contact_a_reused_port(self):
        with patch.object(client, 'control', return_value={'state': 'stopped'}):
            with patch('websockets.sync.client.connect') as connect:
                self.assertEqual(client.stop(Path('/unused-instance')), {'state': 'stopped'})
                connect.assert_not_called()

    def test_corrupt_artifact_is_rejected_without_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'library.jar'
            path.write_bytes(b'bad')
            with self.assertRaisesRegex(RuntimeError, 'sha256 mismatch'):
                client.download('https://unused.example/library.jar', path,
                                {'sha256': hashlib.sha256(b'good').hexdigest()})
            self.assertEqual(path.read_bytes(), b'bad')


if __name__ == '__main__':
    unittest.main()
