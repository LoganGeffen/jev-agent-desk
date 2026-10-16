import hashlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

import test_playground
from server import make_server
from voice import Voice, forwarded_alignment, load_voice_settings


class VoiceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="jev-voice-unit-")
        self.addCleanup(directory.cleanup)
        self.voice = Voice(Path(directory.name) / "voice.jsonl")

    def test_settings_load_only_approved_names_without_evaluating_shell(self):
        source = self.voice.log.with_name("settings")
        source.write_text("# test values only\nexport ELEVENLABS_API_KEY='literal-$(no-execution)'\n"
                          'ELEVENLABS_VOICE_ID="test-voice" # comment\nUNRELATED=ignored\n')
        with patch.dict(os.environ, {}, clear=True):
            load_voice_settings(source)
            self.assertEqual(dict(os.environ), {"ELEVENLABS_API_KEY": "literal-$(no-execution)",
                                               "ELEVENLABS_VOICE_ID": "test-voice"})

    def test_settings_preserve_environment_and_allow_missing_file(self):
        source = self.voice.log.with_name("settings")
        with patch.dict(os.environ, {}, clear=True):
            load_voice_settings(source)
            self.assertFalse(os.environ)
        source.write_text("TYPESAFE_API_KEY=file-typesafe\nELEVENLABS_API_KEY=file-key\nELEVENLABS_VOICE_ID=file-voice\n")
        with patch.dict(os.environ, {"ELEVENLABS_API_KEY": "environment-key"}, clear=True):
            load_voice_settings(source)
            self.assertEqual(os.environ["ELEVENLABS_API_KEY"], "environment-key")
            self.assertEqual(os.environ["ELEVENLABS_VOICE_ID"], "file-voice")
            self.assertEqual(os.environ["TYPESAFE_API_KEY"], "file-typesafe")
            with patch.object(Path, "read_text") as read:
                load_voice_settings(source)
                read.assert_not_called()

    def test_typesafe_loads_on_cold_start_and_when_voice_is_already_configured(self):
        source = self.voice.log.with_name("settings")
        source.write_text("TYPESAFE_API_KEY=file-typesafe\n")
        for environment in ({}, {"ELEVENLABS_API_KEY": "voice-key", "ELEVENLABS_VOICE_ID": "voice-id"}):
            with self.subTest(environment_names=list(environment)), patch.dict(os.environ, environment, clear=True):
                load_voice_settings(source)
                self.assertEqual(os.environ["TYPESAFE_API_KEY"], "file-typesafe")
        with patch.dict(os.environ, {"TYPESAFE_API_KEY": "explicit-key"}, clear=True):
            load_voice_settings(source)
            self.assertEqual(os.environ["TYPESAFE_API_KEY"], "explicit-key")

    def test_invalid_settings_error_does_not_expose_value(self):
        source = self.voice.log.with_name("settings")
        source.write_text("ELEVENLABS_API_KEY='fake-secret-without-closing-quote\n")
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "Invalid ELEVENLABS_API_KEY") as caught:
                load_voice_settings(source)
        self.assertNotIn("fake-secret", str(caught.exception))

    def test_speech_wire_contract_and_secret_exclusion(self):
        with patch.dict("os.environ", {"ELEVENLABS_API_KEY": "fake-private-key", "ELEVENLABS_VOICE_ID": "test-voice"}), \
                patch("voice.urlopen", return_value=io.BytesIO(b"fake-audio")) as send:
            self.assertEqual(self.voice.speak("Hello Luna"), b"fake-audio")
            self.assertNotIn("fake-private-key", json.dumps(self.voice.config()))
        request = send.call_args.args[0]
        self.assertEqual(request.get_header("Xi-api-key"), "fake-private-key")
        self.assertEqual(json.loads(request.data), {"text": "Hello Luna", "model_id": "eleven_flash_v2_5"})
        self.assertIn("/text-to-speech/test-voice?", request.full_url)
        self.assertNotIn("fake-private-key", self.voice.log.read_text())

    def test_speech_relay_requests_and_forwards_only_valid_alignment(self):
        alignment = {'chars': ['H', 'i'], 'charStartTimesMs': [0, 40], 'charDurationsMs': [40, 50]}
        frames = [{'audio': 'QQ==', 'alignment': alignment, 'normalizedAlignment': {'chars': ['x']}},
                  {'audio': 'Qg==', 'alignment': {'chars': ['H'], 'charStartTimesMs': [0]}},
                  {'audio': None, 'isFinal': True}]

        class Provider:
            def __init__(self):
                self.sent = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def send(self, message):
                self.sent.append(json.loads(message))

            def close(self):
                pass

            def __iter__(self):
                return iter([json.dumps(frame) for frame in frames])

        class Browser:
            def __init__(self):
                self.sent = []

            def __iter__(self):
                return iter([json.dumps({'text': 'Hi '}), json.dumps({'text': ''})])

            def send(self, message):
                self.sent.append(json.loads(message))

            def close(self):
                pass

        provider, browser = Provider(), Browser()
        with patch.dict("os.environ", {"ELEVENLABS_API_KEY": "fake-private-key", "ELEVENLABS_VOICE_ID": "test-voice"}), \
                patch("voice.connect", return_value=provider) as dial:
            self.voice.speech_relay(browser, 'current')
        self.assertIn('sync_alignment=true', dial.call_args.args[0])
        self.assertEqual(browser.sent, [
            {'audio': 'QQ==', 'alignment': {'chars': ['H', 'i'], 'starts': [0, 40], 'durations': [40, 50]}},
            {'audio': 'Qg=='}, {'isFinal': True}])
        self.assertNotIn('normalizedAlignment', json.dumps(browser.sent))
        self.assertNotIn('fake-private-key', json.dumps(browser.sent))

    def test_alignment_forwarding_rejects_malformed_values(self):
        good = {'chars': ['a'], 'charStartTimesMs': [0], 'charDurationsMs': [5]}
        self.assertEqual(forwarded_alignment({'alignment': good}), {'chars': ['a'], 'starts': [0], 'durations': [5]})
        for bad in [None, [], {}, {**good, 'chars': 'a'}, {**good, 'charDurationsMs': [1, 2]}, {**good, 'chars': [1]},
                    {**good, 'charStartTimesMs': [-1]}, {**good, 'charDurationsMs': [True]}, {**good, 'chars': ['x' * 9]},
                    {'chars': ['a'] * 4001, 'charStartTimesMs': [0] * 4001, 'charDurationsMs': [1] * 4001}]:
            self.assertIsNone(forwarded_alignment({'alignment': bad}))

    def test_manual_recognition_preserves_explicit_audio_boundaries_without_changing_browser_vad(self):
        class Socket:
            def __init__(self, frames, path='/'):
                self.frames, self.sent = frames, []
                self.request = SimpleNamespace(path=path)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                return iter(map(json.dumps, self.frames))

            def send(self, message):
                self.sent.append(json.loads(message))

            def close(self):
                pass

        audio = {'message_type': 'input_audio_chunk', 'audio_base_64': 'AAE='}
        transcripts = [{'message_type': 'session_started'}, {'message_type': 'committed_transcript', 'text': 'whole turn'}]
        for path, strategy in [('/', 'vad'), ('/?commit_strategy=manual', 'manual')]:
            with self.subTest(strategy=strategy):
                browser = Socket([audio, {**audio, 'commit': True}], path)
                provider = Socket(transcripts)
                with patch.dict(os.environ, {'ELEVENLABS_API_KEY': 'fake-key', 'ELEVENLABS_VOICE_ID': 'voice'}), \
                        patch('voice.connect', return_value=provider) as dial:
                    self.voice.relay(browser)
                self.assertIn('commit_strategy=' + strategy, dial.call_args.args[0])
                expected = [{**audio, 'sample_rate': 16000}, {**audio, 'sample_rate': 16000}]
                if strategy == 'manual':
                    expected[0]['commit'], expected[1]['commit'] = False, True
                self.assertEqual(provider.sent, expected)
                self.assertEqual(browser.sent, transcripts)

        for path, frames in [('/?commit_strategy=unknown', [audio]),
                             ('/?commit_strategy=manual', [{**audio, 'commit': 'true'}])]:
            with self.subTest(path=path, invalid=frames):
                browser, provider = Socket(frames, path), Socket([])
                with patch.dict(os.environ, {'ELEVENLABS_API_KEY': 'fake-key', 'ELEVENLABS_VOICE_ID': 'voice'}), \
                        patch('voice.connect', return_value=provider):
                    self.voice.relay(browser)
                self.assertEqual(provider.sent, [])

    def test_missing_key_and_invalid_text_do_not_call_provider(self):
        with patch.dict("os.environ", {}, clear=True), patch("voice.urlopen") as send:
            with self.assertRaisesRegex(RuntimeError, "not configured"):
                self.voice.speak("Hello")
            send.assert_not_called()
        with patch.dict("os.environ", {"ELEVENLABS_API_KEY": "fake", "ELEVENLABS_VOICE_ID": "voice"}):
            for text in [None, "", " " * 4, "x" * 20001]:
                with self.assertRaises(ValueError):
                    self.voice.speak(text)

    def test_provider_error_never_copies_raw_payload(self):
        error = HTTPError("url", 401, "private provider payload", {}, io.BytesIO(b"private provider payload"))
        with patch.dict("os.environ", {"ELEVENLABS_API_KEY": "fake", "ELEVENLABS_VOICE_ID": "voice"}), \
                patch("voice.urlopen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "HTTP 401") as caught:
                self.voice.speak("Hello")
        self.assertNotIn("private", str(caught.exception) + self.voice.log.read_text())

    def test_websocket_rejects_other_origins_before_provider_connection(self):
        server = self.voice.start("http://127.0.0.1:12345")
        self.addCleanup(server.shutdown)
        with patch("voice.connect") as provider:
            with self.assertRaises(InvalidStatus) as caught:
                connect(self.voice.url, origin="https://unrelated.example")
            self.assertEqual(caught.exception.response.status_code, 403)
            provider.assert_not_called()


class PrefixVectorTests(unittest.TestCase):
    def test_shared_vectors_are_python_code_point_prefixes_with_exact_utf8_hashes(self):
        vectors = json.loads((Path(__file__).parent / "test_prefix_vectors.json").read_text())["vectors"]
        for vector in vectors:
            with self.subTest(vector["name"]):
                self.assertEqual(vector["source"][:vector["chars"]], vector["prefix"])
                self.assertEqual(len(vector["prefix"]), vector["chars"])
                self.assertEqual(hashlib.sha256(vector["prefix"].encode("utf-8")).hexdigest(), vector["sha256"])
        by_name = {vector["name"]: vector for vector in vectors}
        astral = by_name["astral ends the prefix"]
        self.assertNotEqual(len(astral["prefix"].encode("utf-16-le")) // 2, astral["chars"])
        composed, decomposed = by_name["accent and astral"], by_name["decomposed accent is not normalized"]
        self.assertNotEqual(composed["sha256"], decomposed["sha256"])


class VoiceHTTPTests(unittest.TestCase):
    def setUp(self):
        fixture = test_playground.PlaygroundTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.app = fixture.app

    def test_voice_endpoints(self):
        server = make_server(self.app)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        for filename in ("voice.js", "microphone.js"):
            with urlopen(url + "/" + filename) as response:
                self.assertEqual(response.status, 200)
        request = Request(url + "/api/speech", data=b'{"text":"hello"}', headers={"Content-Type": "application/json"})
        with patch.object(self.app.voice, "speak", return_value=b"audio"):
            with urlopen(request) as response:
                self.assertEqual(response.read(), b"audio")
                self.assertEqual(response.headers.get_content_type(), "audio/mpeg")
            request.add_header("Origin", "https://unrelated.example")
            with self.assertRaises(HTTPError) as caught:
                urlopen(request)
            self.assertEqual(caught.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
