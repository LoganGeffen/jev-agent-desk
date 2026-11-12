import asyncio
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import shutil
import subprocess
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
            async def failure_lifecycle(self):
                return {}
            async def close(self):
                self.closed = True
        host = Host()
        messages = [{'type': 'hello', 'protocol': 1, 'buildCommit': voice.COMMIT}, {'type': 'inspectAudio'}]
        with patch.object(voice, 'Host', return_value=host), patch.object(voice, 'read_message', side_effect=messages), patch.object(voice, 'reply'), patch.object(voice, 'record_failure') as record:
            with self.assertRaises(RuntimeError) as raised:
                asyncio.run(voice.main())
            self.assertIs(raised.exception, error)
            record.assert_called_once_with(error, 'inspectAudio', lifecycle={})
            self.assertTrue(host.closed)

    def test_failure_record_write_error_does_not_mask_original(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()):
            result = voice.record_failure(OSError('transport failed'), 'inspectAudio', Path(directory) / 'missing' / 'failure.json')
        self.assertEqual(result['reason'], 'transport_failed')


    def test_lifecycle_privacy_and_bounded_history(self):
        private = {'event': 'channel_error', 'time_ms': 123, 'peer': 'connected',
                   'error_detail': 'sctp-failure', 'sctp_cause': 12,
                   'message': 'TOKEN secret SDP private speech', 'url': 'private',
                   'reason': 'private arbitrary reason'}
        result = voice.safe_lifecycle({'events': [private] * 70, 'first_failure': private})
        self.assertEqual(len(result['events']), 32)
        self.assertEqual(result['first_failure']['sctp_cause'], 12)
        self.assertNotIn('private', json.dumps(result))
        self.assertNotIn('secret', json.dumps(result))
        self.assertNotIn('reason', result['first_failure'])

    @unittest.skipUnless(shutil.which('node'), 'Node executes browser event callbacks without audio')
    def test_actual_browser_callbacks_preserve_first_cause_and_requested_close(self):
        page_script = voice.PAGE.split('<script>', 1)[1].split('</script>', 1)[0]
        setup = """
          global.window = {}; global.document = {body:{appendChild(){}}};
          global.Audio = class { play(){return Promise.resolve();} pause(){} };
          global.RTCPeerConnection = class {
            constructor(){ global.peer=this; this.connectionState='connected';
              this.iceConnectionState='connected'; this.iceGatheringState='complete'; }
            addTransceiver(){} createDataChannel(){return this.channel={readyState:'open'};}
            async createOffer(){return {sdp:'PRIVATE_SDP'};}
            async setLocalDescription(value){this.localDescription=value;}
            close(){this.connectionState='closed';this.channel.readyState='closed';this.channel.onclose();}
          };
        """
        for requested, transport_first in ((False, False), (False, True), (True, False)):
            run = """
              await window.voice.handle({type:'startTransport'});
              peer.channel.onopen();
              if (REQUESTED) { await window.voice.close(); }
              else {
                peer.channel.onerror({error:{errorDetail:'sctp-failure',sctpCauseCode:12,message:'SECRET'}});
                if (TRANSPORT_FIRST) { peer.connectionState='failed'; peer.onconnectionstatechange(); }
                peer.channel.readyState='closed'; peer.channel.onclose();
                peer.connectionState='failed'; peer.onconnectionstatechange();
                for(let i=0;i<50;i++) peer.oniceconnectionstatechange();
                try { await window.voice.handle({type:'inspectAudio'}); }
                catch(error) { if(error.message!==(TRANSPORT_FIRST?'transport failed':'data channel closed')) throw error; }
              }
              console.log(JSON.stringify(window.voice.lifecycle()));
            """.replace('REQUESTED', str(requested).lower()).replace('TRANSPORT_FIRST', str(transport_first).lower())
            process = subprocess.run(['node', '-e', setup + page_script + '(async()=>{' + run + '})().catch(e=>{process.exit(1)});'], capture_output=True, text=True, check=True)
            result = voice.safe_lifecycle(json.loads(process.stdout))
            self.assertNotIn('SECRET', json.dumps(result))
            if requested:
                self.assertEqual(result['first_failure'], {})
                self.assertTrue(result['events'][-1]['requested_close'])
            else:
                self.assertEqual(len(result['events']), 32)
                self.assertEqual(result['first_failure']['reason'], 'transport failed' if transport_first else 'data channel closed')
                self.assertEqual(result['first_error']['error_detail'], 'sctp-failure')
                self.assertEqual(result['first_error']['sctp_cause'], 12)
                self.assertEqual(result['first_failure']['peer'], 'failed' if transport_first else 'connected')
                self.assertEqual(result['first_failure']['channel'], 'open' if transport_first else 'closed')
                self.assertGreater(result['first_failure']['time_ms'], 0)


    def test_periodic_diagnostics_include_time_and_process(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()):
            path = Path(directory) / 'samples.jsonl'
            with patch.object(voice, 'DIAGNOSTICS_PATH', path):
                host = voice.Host()
                host.record_diagnostics({'type': 'voice_diagnostics', 'peer_state': 'connected'})
                sample = json.loads(path.read_text())
        self.assertEqual(sample['pid'], voice.os.getpid())
        self.assertTrue(sample['timestamp'].endswith('+00:00'))


if __name__ == '__main__':
    unittest.main()
