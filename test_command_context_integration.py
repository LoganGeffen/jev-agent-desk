import unittest
from team_runtime.context_hook import command_guidance


class CommandContextIntegrationTests(unittest.TestCase):
    def test_optional_command_guidance(self):
        guidance = command_guidance({'command_context': {'enabled': True}}, {})
        self.assertIn('command_tasks/command_task', guidance)
        self.assertIn('uncertain tasks are not ready actions', guidance)
        self.assertEqual(command_guidance({}, {}), '')
