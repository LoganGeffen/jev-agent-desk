from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from team_runtime.voice_switching import TmuxVoiceDriver


class MediaProcessTreeTests(unittest.TestCase):
    def test_launcher_and_windows_child_are_one_media_owner_but_other_launcher_is_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = []
            for pid, parent, command in [('10','1','codex'), ('20','10','codex-voice-host'),
                    ('21','20','VoicePushToTalk.exe'), ('30','10','codex-voice-host')]:
                path = Path(directory)/pid; path.mkdir(); paths.append(path)
                fields = ['S', parent] + ['0']*17 + ['123']
                (path/'stat').write_text(pid+' (fixture) '+' '.join(fields))
                (path/'cmdline').write_bytes(command.encode()+b'\0')
            driver = object.__new__(TmuxVoiceDriver)
            driver.validate = lambda target: {'pid': 10}
            with patch('team_runtime.voice_switching._descendant_processes', return_value=paths):
                self.assertEqual(driver.active_media_processes(None), {'20:123','30:123'})
            with patch('team_runtime.voice_switching._descendant_processes', return_value=paths[:3]):
                self.assertEqual(driver.active_media_processes(None), {'20:123'})


if __name__ == '__main__':
    unittest.main()
