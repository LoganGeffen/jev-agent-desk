from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from team_runtime.voice_intent import NativeVoiceIntent
from team_runtime.voice_switch_types import SwitchRefused
from test_voice_switching import target
import test_voice_native_admission as native


class IntentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.target = replace(target('a'), codex_home=str(self.home))
        self.path = self.home/'original.jsonl'
        self.path.write_text(json.dumps({'type':'session_meta','payload':{'id':self.target.thread_id}})+'\n')
        with closing(sqlite3.connect(self.home/'state_5.sqlite')) as db:
            db.execute('CREATE TABLE threads(id TEXT, rollout_path TEXT)')
            db.execute('INSERT INTO threads VALUES (?,?)', (self.target.thread_id,str(self.path)))
            db.commit()
        self.guard = NativeVoiceIntent(SimpleNamespace(validate=lambda t: None), settle_seconds=0)
        self.ordinal = 0

    def add(self, kind, payload):
        self.ordinal += 1
        with self.path.open('a') as f:
            f.write(json.dumps({'ordinal':self.ordinal,'type':kind,'payload':payload})+'\n')

    def spoken(self, text, role='user'):
        self.add('realtime_item', {'type':'transcript_segment','role':role,'text':text})

    def backing(self, text, voice=True, turn='turn1', invocation=True):
        if voice:
            text='<realtime_delegation><input>'+text+'</input><transcript_delta>ignored</transcript_delta></realtime_delegation>'
        self.add('response_item', {'type':'message','role':'user','content':[{'type':'input_text','text':text}], 'internal_chat_message_metadata_passthrough':{'turn_id':turn}})
        if invocation:
            self.add('response_item', {'type':'custom_tool_call','name':'exec','internal_chat_message_metadata_passthrough':{'turn_id':turn}})

    def test_newer_correction_already_recorded_refuses(self):
        self.spoken('switch to ML'); self.backing('switch to ML'); self.spoken('wait never mind')
        with self.assertRaises(SwitchRefused): self.guard.prepare(self.target)

    def test_transcript_finalized_after_delegation_is_accepted_after_settle(self):
        self.spoken('earlier words'); self.backing('switch to ML')
        with patch('team_runtime.voice_intent.time.sleep', side_effect=lambda _: self.spoken('switch to ML')):
            captured=self.guard.prepare(self.target)
        self.guard.check(self.target,captured)
        self.spoken('wait never mind')
        with self.assertRaises(SwitchRefused): self.guard.check(self.target,captured)

    def test_newer_user_record_cancels_even_if_words_repeat(self):
        self.spoken('switch to ML'); self.backing('switch to ML')
        captured=self.guard.prepare(self.target)
        self.spoken('switch to ML')
        with self.assertRaises(SwitchRefused): self.guard.check(self.target,captured)

    def test_assistant_rendition_cannot_cancel_and_typed_requests_work(self):
        self.spoken('old speech'); self.backing('switch to ML',voice=False)
        captured=self.guard.prepare(self.target)
        self.spoken('wait never mind', role='assistant')
        self.guard.check(self.target,captured)

    def test_empty_input_evidence_tail_does_not_replace_original(self):
        self.spoken('switch to ML'); self.backing('switch to ML'); self.backing('')
        self.guard.check(self.target,self.guard.prepare(self.target))

    def test_stale_invocation_cannot_adopt_already_delegated_correction(self):
        self.spoken('switch'); self.backing('switch')
        self.spoken('never mind'); self.backing('never mind',turn='turn2',invocation=False)
        with self.assertRaises(SwitchRefused): self.guard.prepare(self.target)

    def test_same_turn_correction_after_tool_emission_refuses(self):
        self.spoken('switch'); self.backing('switch')
        self.spoken('never mind'); self.backing('never mind',turn='turn1',invocation=False)
        with self.assertRaises(SwitchRefused): self.guard.prepare(self.target)

    def test_new_speech_before_typed_request_dispatch_refuses(self):
        self.backing('switch',voice=False); self.spoken('never mind')
        with self.assertRaises(SwitchRefused): self.guard.prepare(self.target)

    def test_wrong_thread_and_unavailable_history_refuse(self):
        with self.assertRaises(SwitchRefused): self.guard.prepare(self.target)
        self.spoken('switch'); self.backing('switch')
        self.path.write_text(self.path.read_text().replace(self.target.thread_id, 'wrong'))
        with self.assertRaises(SwitchRefused): self.guard.prepare(self.target)


class CancellationEffectsTests(unittest.TestCase):
    def setUp(self):
        self.fixture=native.NativeAdmissionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.f=self.fixture
        self.f.native_home_start()
        self.f.controller.status()

    def test_correction_before_release_preserves_call(self):
        guard=Mock()
        guard.check.side_effect=SwitchRefused('switch_superseded','new input')
        self.f.controller.intent_guard=guard
        result=self.f.controller.switch(self.f.worker.key)
        self.assertEqual(result['result'],'cancelled')
        self.assertEqual(result['owner'],self.f.home.label)
        self.assertEqual(self.f.native.released,[])
        self.assertEqual(self.f.started,[])

    def test_queued_correction_after_close_prevents_target_start(self):
        guard=Mock()
        guard.check.side_effect=[None,None,SwitchRefused('switch_superseded','new input')]
        self.f.controller.intent_guard=guard
        result=self.f.controller.switch(self.f.worker.key)
        self.assertEqual(result['result'],'cancelled')
        self.assertEqual(result['status'],'no_owner')
        self.assertEqual(self.f.started,[])
        self.assertEqual(len(self.f.native.released),1)

    def test_standalone_return_cancellation_keeps_worker_and_return_stack(self):
        self.f.controller.switch(self.f.worker.key)
        guard=Mock()
        guard.check.side_effect=SwitchRefused('switch_superseded','new input')
        self.f.controller.intent_guard=guard
        result=self.f.controller.return_()
        self.assertEqual(result['result'],'cancelled')
        self.assertEqual(result['owner'],self.f.worker.label)
        self.assertEqual(result['return_to'],[self.f.home.label])
        self.assertEqual(self.f.started,[self.f.worker])

    def test_identity_failure_does_not_claim_preserved_owner(self):
        guard=Mock()
        guard.check.side_effect=SwitchRefused('identity_changed','changed source')
        self.f.controller.intent_guard=guard
        result=self.f.controller.switch(self.f.worker.key)
        self.assertEqual(result['status'],'unknown')
        self.assertIsNone(result['owner'])
        self.assertFalse(result['detail']['source_preserved'])
        self.assertEqual(self.f.native.released,[])
