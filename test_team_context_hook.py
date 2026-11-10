import copy
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from team_runtime.context_hook import build, snapshot, scope_context, main, pending_evidence


SESSION='00000000-0000-4000-8000-000000000001'


class ContextHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        visual=self.root/'visual.py'
        visual.write_text("def context_output(payload,config,environ):\n return {'hookSpecificOutput':{'additionalContext':'Desk presentation guidance'}}\n")
        self.profile={'project':str(self.root),'memory_sockets':{'work':'/private/work.sock'},
            'visual_hook':str(visual),'receipts':str(self.root/'receipts'),'integration_config':str(self.root/'integration.json')}
        (self.root/'integration.json').write_text('{}')
        self.payload={'session_id':SESSION,'cwd':str(self.root),'hook_event_name':'UserPromptSubmit'}

    def test_only_main_conversation_in_exact_project_gets_context(self):
        for change in ({'cwd':'/other'},{'agent_id':'child'},{'hook_event_name':'Stop'},{'session_id':'bad'}):
            with self.subTest(change=change):
                with patch('team_runtime.context_hook.snapshot') as fetch:
                    self.assertIsNone(build(self.profile,{**self.payload,**change},{},fetch=fetch))
                    fetch.assert_not_called()

    def test_each_prompt_and_post_compaction_boot_get_fresh_snapshot(self):
        fetch=lambda _: [{'scope':'work','availability':'available','marker':'fresh'}]
        first,receipt=build(self.profile,self.payload,{},fetch=fetch)
        second,other=build(self.profile,{**self.payload,'hook_event_name':'SessionStart','source':'compact'},{},fetch=fetch)
        self.assertNotEqual(receipt['snapshot_id'],other['snapshot_id'])
        self.assertEqual(second['hookSpecificOutput']['hookEventName'],'SessionStart')
        self.assertIn('Desk presentation guidance',first['hookSpecificOutput']['additionalContext'])
        self.assertIn('not a new user request',first['hookSpecificOutput']['additionalContext'])
        self.assertEqual(other['source'],'compact')

    def test_budget_is_bounded_and_originals_are_not_changed(self):
        context={'scope':'work','mandate_revision':3,'findings':[{'finding_id':str(i),'text':'長'*10000,
            'evidence_refs':['source:1'],'mandate_revision':1,'work_status':'stale_mandate'} for i in range(8)],
            'context_window':{'findings':{'total_matching':1000}}}
        original=copy.deepcopy(context)
        def read(path,scope,tool,**kwargs):
            return context if tool=='team_context' else {'scope':scope,'sources':[]}
        with patch('team_runtime.context_hook.request',side_effect=read):
            result=snapshot({'work':'/private/work.sock'})
        self.assertLess(len(json.dumps(result).encode()),6500)
        self.assertEqual(result[0]['totals']['findings'],1000)
        self.assertEqual(result[0]['omitted']['findings'],999)
        self.assertTrue(result[0]['records']['findings'][0]['content_omitted'])
        self.assertEqual(context,original)

    def test_unavailable_and_cross_scope_reads_are_not_reported_current(self):
        with patch('team_runtime.context_hook.request',side_effect=OSError):
            self.assertEqual(scope_context('work','/missing')['availability'],'unavailable')
        with patch('team_runtime.context_hook.request',return_value={'scope':'personal'}):
            self.assertEqual(scope_context('work','/other')['availability'],'unavailable')

    def test_content_snapshot_and_malformed_pending_event(self):
        evidence=pending_evidence({'pending_events':[{'record_id':3,'payload':{
            'message':{'id':'mail-3','subject':'Appointment cancelled'}}}]})
        self.assertEqual(evidence['records'][0]['messages'][0]['subject'],'Appointment cancelled')
        def read(path,scope,tool,**kwargs):
            return {'scope':scope,'mandate_revision':0,'pending_events':[None]} if tool=='team_context' else {'scope':scope,'sources':[]}
        with patch('team_runtime.context_hook.request',side_effect=read):
            self.assertEqual(scope_context('work','/invalid')['availability'],'unavailable')

    def test_slow_unix_reads_use_short_timeouts_and_scopes_fetch_in_parallel(self):
        def read(path,scope,tool,**kwargs):
            self.assertLessEqual(kwargs['timeout'],.5)
            time.sleep(.04)
            return {'scope':scope,'mandate_revision':0} if tool=='team_context' else {'scope':scope,'sources':[]}
        started=time.monotonic()
        with patch('team_runtime.context_hook.request',side_effect=read):
            result=snapshot({'work':'w','personal':'p','jev':'j'})
        self.assertLess(time.monotonic()-started,.2)
        self.assertEqual({s['scope'] for s in result},{'work','personal','jev'})

    def test_receipt_contains_metadata_not_private_context(self):
        output,receipt=build(self.profile,self.payload,{},fetch=lambda _:[{'scope':'work','availability':'available','text':'PRIVATE CANARY'}])
        self.assertIn('PRIVATE CANARY',output['hookSpecificOutput']['additionalContext'])
        self.assertNotIn('PRIVATE CANARY',json.dumps(receipt))

    def test_working_memory_mode_preserves_bounded_supervision_inbox(self):
        memory=self.root/'memory';memory.mkdir();self.profile['working_memory']=str(memory)
        scope={'scope':'work','availability':'available','mandate_revision':1,
            'records':{
                'supervised_runs':[{'record_id':1,'supervision_id':'supervision-visible',
                    'status':'running','attention':'quiet'}],
                'result_inbox':[{'record_id':2,'notice_id':'notice-visible','kind':'result',
                    'status':'pending','summary':'Reviewed result ready.'}]},
            'totals':{'supervised_runs':1,'result_inbox':1},
            'omitted':{'supervised_runs':0,'result_inbox':0}}

        output,_=build(self.profile,self.payload,{},fetch=lambda _:[scope])

        context=output['hookSpecificOutput']['additionalContext']
        self.assertIn('supervision-visible',context)
        self.assertIn('notice-visible',context)
        self.assertIn('Reviewed result ready.',context)
        self.assertIn('do not narrate it',context)
        self.assertLess(len(context.encode()),12000)

    def test_pending_appointment_changes_survive_stale_brief_and_provider_failure(self):
        memory=self.root/'memory';memory.mkdir();self.profile['working_memory']=str(memory)
        (memory/'work-brief.json').write_text(json.dumps({'scope':'work','updated_at':100,
            'mandate_revision':0,'facts':[{'text':'Old appointment at 10 AM','evidence_refs':['mail:old']}]}))
        for subject in ('Appointment changed to 12:47 PM', 'Appointment cancelled'):
            with self.subTest(subject=subject):
                current={'scope':'work','mandate_revision':0,'pending_events':[
                    {'record_id':9,'source_id':'mail','payload':{'messages':[{'id':'new','subject':subject}]}}],
                    'context_window':{'pending_events':{'total_matching':11}}}
                status={'scope':'work','sources':[],
                    'role_progress':[{'role':'awareness','pending_events':11}],
                    'pending_holes':[{'created_at':200,'description':'awareness provider failed: TimeoutExpired'}]}
                def read(path,scope,tool,**kwargs):
                    return current if tool=='team_context' else status
                with patch('team_runtime.context_hook.request',side_effect=read):
                    output,_=build(self.profile,self.payload,{})
                text=output['hookSpecificOutput']['additionalContext']
                self.assertIn(subject,text)
                self.assertIn('"record_id":9',text)
                self.assertIn('"total":11',text)
                self.assertIn('TimeoutExpired',text)
                self.assertIn('analysis_pending; brief may be outdated',text)
                self.assertNotIn('current_mandate;',text)

    def test_memory_overflow_removes_facts_not_live_evidence_or_guidance(self):
        memory=self.root/'memory';memory.mkdir();self.profile['working_memory']=str(memory)
        for scope in ('work','personal','jev'):
            self.profile['memory_sockets'][scope]='/'+scope
            (memory/(scope+'-brief.json')).write_text(json.dumps({'scope':scope,'mandate_revision':0,
                'updated_at':100,'facts':[{'text':'fact '*120,'evidence_refs':['source']} for _ in range(20)]}))
        scopes=[{'scope':scope,'availability':'available','mandate_revision':0,
                 'unanalysed_evidence':{'records':[{'record_id':1,'subject':'Changed appointment'}],'total':1}}
                for scope in self.profile['memory_sockets']]
        with patch('team_runtime.context_hook.visual_context',return_value='presentation '*400):
            output,receipt=build(self.profile,self.payload,{},fetch=lambda _:scopes)
        text=output['hookSpecificOutput']['additionalContext']
        self.assertLessEqual(receipt['bytes'],12000)
        self.assertIn('Changed appointment',text)
        self.assertIn('Current user corrections override synthesis',text)
        self.assertIn('"omitted":',text)

    def test_main_rejects_oversized_and_malformed_input_without_delegation(self):
        profile=self.root/'profile.json';profile.write_text(json.dumps(self.profile))
        for raw in ('{', json.dumps({'padding':'x'*(1024*1024)})):
            output=io.StringIO()
            with patch('sys.stdin',io.StringIO(raw)),patch('sys.stdout',output),patch('team_runtime.context_hook.build') as make:
                self.assertEqual(main(profile),0)
                make.assert_not_called()
            self.assertIn('invalid or oversized hook input',json.loads(output.getvalue())['systemMessage'])

    def test_real_cli_entrypoint_outputs_only_hook_json_and_writes_metadata_receipt(self):
        profile=self.root/'profile.json';profile.write_text(json.dumps(self.profile))
        output=io.StringIO()
        with patch('sys.stdin',io.StringIO(json.dumps(self.payload))),patch('sys.stdout',output),patch('team_runtime.context_hook.request',side_effect=OSError):
            self.assertEqual(main(profile),0)
        value=json.loads(output.getvalue())
        self.assertEqual(value['hookSpecificOutput']['hookEventName'],'UserPromptSubmit')
        receipt=json.loads((self.root/'receipts'/f'{SESSION}.json').read_text())
        self.assertEqual(receipt['scope_availability'],{'work':'unavailable'})


if __name__=='__main__':unittest.main()
