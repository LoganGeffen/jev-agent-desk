import tempfile
from pathlib import Path
import unittest
from team_runtime.context_hook import command_guidance


class CommandContextIntegrationTests(unittest.TestCase):
    def test_optional_trusted_helper_and_bound(self):
        with tempfile.TemporaryDirectory() as folder:
            helper=Path(folder)/'helper.py'
            helper.write_text("def command_context(config,payload):\n    return 'registered work' if payload.get('session_id') == 'central' else ''\n")
            profile={'command_context':{'module':str(helper),'config':'private'}}
            self.assertEqual(command_guidance(profile,{'session_id':'central'}),'registered work')
            self.assertEqual(command_guidance(profile,{'session_id':'other'}),'')
            helper.write_text("def command_context(config,payload):\n    return 'x' * 2100\n")
            self.assertEqual(command_guidance(profile,{}),'')
            self.assertEqual(command_guidance({},{}),'')
