import asyncio
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('voice_browser', Path(__file__).parent / 'tools/windows/voice_browser.py')
voice = importlib.util.module_from_spec(spec)
spec.loader.exec_module(voice)


class BrowserFailureTests(unittest.TestCase):
    def test_diagnostic_classifies_failure_without_raw_exception(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'failure.json'
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                result = voice.record_failure(RuntimeError('Page.evaluate: Error: data channel closed\nSDP=private TOKEN=secret user words'), 'inspectAudio', target)
            self.assertEqual(result['reason'], 'data_channel_closed')
            self.assertEqual(json.loads(target.read_text()), result)
            self.assertEqual(json.loads(stderr.getvalue()), result)
            self.assertNotIn('private', target.read_text())
            self.assertNotIn('secret', target.read_text())
            self.assertNotIn('user words', target.read_text())
            self.assertEqual(result['stage'], 'inspectAudio')
            self.assertTrue(result['timestamp'])

    def test_unknown_exception_and_stage_are_not_logged_verbatim(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()):
            result = voice.record_failure(ValueError('confidential SDP'), 'private user utterance', Path(directory) / 'failure.json')
        self.assertEqual(result['reason'], 'unclassified')
        self.assertEqual(result['stage'], 'unknown')
        self.assertNotIn('confidential', json.dumps(result))

    def test_actual_main_reports_operation_and_preserves_failure_and_cleanup(self):
        error = RuntimeError('transport failed: secret')
        class Host:
            closed = False
            async def handle(self, message):
                raise error
            async def close(self):
                self.closed = True
        host = Host()
        messages = [{'type': 'hello', 'protocol': 1, 'buildCommit': voice.COMMIT}, {'type': 'inspectAudio'}]
        with patch.object(voice, 'Host', return_value=host), patch.object(voice, 'read_message', side_effect=messages), patch.object(voice, 'reply'), patch.object(voice, 'record_failure') as record:
            with self.assertRaises(RuntimeError) as raised:
                asyncio.run(voice.main())
            self.assertIs(raised.exception, error)
            record.assert_called_once_with(error, 'inspectAudio')
            self.assertTrue(host.closed)

    def test_failure_record_write_error_does_not_mask_original(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()):
            result = voice.record_failure(OSError('transport failed'), 'inspectAudio', Path(directory) / 'missing' / 'failure.json')
        self.assertEqual(result['reason'], 'transport_failed')


if __name__ == '__main__':
    unittest.main()
