import copy
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from team_runtime.context_hook import build, snapshot, scope_context, main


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
