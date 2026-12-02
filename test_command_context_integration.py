import unittest
from team_runtime.context_hook import command_guidance


class CommandContextIntegrationTests(unittest.TestCase):
    def test_static_guidance_only_when_integration_configured(self):
        text = command_guidance({'command_context': {'module': '/nonexistent.py', 'config': 'private'}}, {})
        self.assertIn('command_tasks', text)
        self.assertLess(len(text.encode()), 2000)
        self.assertEqual(command_guidance({}, {}), '')
