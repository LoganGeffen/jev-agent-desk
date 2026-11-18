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

    def test_command_pointer_does_not_read_live_desk_on_hook_deadline(self):
        from team_runtime.context_hook import command_guidance
        self.profile['command_context'] = {'module': '/unavailable/network-module.py', 'config': '/private/config'}
        text = command_guidance(self.profile, self.payload)
        self.assertIn('command_tasks', text)
        self.assertIn('inventory is not reconciliation', text)

    def test_legacy_three_scope_metadata_growth_preserves_bounded_context(self):
        memory = self.root/'memory'; memory.mkdir()
        self.profile.update(working_memory=str(memory), command_context={'module': '/unused'},
                            memory_sockets={s: '/private/'+s+'/monitor.sock' for s in ('work', 'jev', 'personal')})
        for scope in self.profile['memory_sockets']:
            (memory/(scope+'-brief.json')).write_text(json.dumps({'scope': scope, 'updated_at': 100,
                'mandate_revision': 1, 'facts': [{'text': 'Current '+scope+' obligation '+str(index)+' '+('detail '*40),
                    'evidence_refs': ['source:'+scope+':'+str(index)]} for index in range(5 if scope == 'work' else 1)]}))
        def read(path, scope, tool, **kwargs):
            if tool == 'team_status':
                return {'scope': scope, 'sources': [], 'role_progress': [{'role':'awareness', 'pending_events':357}]}
            return {'scope': scope, 'mandate_revision':1,
                'pending_events':[{'record_id':i, 'source_id':'retained-source-'+('x'*50),
                    'payload':{'messages':[{'id':'message', 'subject':'Reply received'}]}} for i in range(8)],
                'followup_registry': {'total': 1500, 'by_status':{'open':400, 'waiting':600, 'closed':500},
                    'coverage': {'tracked_unit_versions_pending':357, 'windows':[{'start':'2026-11-01', 'end':'2026-11-17'}]},
                    'candidate_review': {'long_metadata':'metadata '*200}},
                'context_window': {'pending_events': {'total_matching':357}}}
        with patch('team_runtime.context_hook.request', side_effect=read):
            scopes = snapshot(self.profile['memory_sockets'])
        original = copy.deepcopy(scopes)
        with patch('team_runtime.context_hook.visual_context', return_value='presentation '*60):
            output, receipt = build(self.profile, self.payload, {}, fetch=lambda _: scopes)
        text = output['hookSpecificOutput']['additionalContext']
        self.assertLessEqual(receipt['bytes'],12000)
        self.assertIn('tracked_unit_versions_pending', text)
        self.assertIn('357', text)
        self.assertIn('source:work:4', text)
        self.assertIn('team_recall', text)
        self.assertEqual(scopes, original)

    def test_slow_health_read_preserves_fresh_context_inside_shared_deadline(self):
        from team_runtime import TeamRuntime
        from team_runtime.monitor import ReadSocket
        runtime = TeamRuntime(self.root/'team.sqlite')
        self.addCleanup(runtime.close)
        original_context = runtime.context
        def delayed_context(scope):
            time.sleep(.24)
            return original_context(scope)
        def delayed_status(scope):
            time.sleep(.3)
            return {'scope': scope, 'sources': []}
        runtime.context = delayed_context
        runtime.status = delayed_status
        server = ReadSocket(runtime, self.root/'read.sock', 'work')
        server.start()
        self.addCleanup(server.stop)
        started = time.monotonic()
        result = scope_context('work', server.path, timeout=.4)
        self.assertLess(time.monotonic()-started, .55)
        self.assertEqual(result['availability'], 'available')
        self.assertEqual(result['context']['scope'], 'work')
        self.assertEqual(result['status_availability'], 'unavailable')
        self.assertIsNone(result['source_errors'])
        self.assertFalse(result['source_health_complete'])
        self.assertIsNone(result['oldest_success_at'])

    def test_live_session_observation_reaches_hook_and_timestamp_only_is_semantic_noop(self):
        from team_runtime.context_hook import semantic_hash
        live = {'coverage': 'observed', 'observed_at': 1, 'sessions': [{'thread_id': 'actual', 'activity': 'unknown'}]}
        def read(path, scope, tool, **kwargs):
            return ({'scope': scope, 'mandate_revision': 1, 'conversation_support': {'live_sessions': live}}
                    if tool == 'team_context' else {'scope': scope, 'sources': []})
        with patch('team_runtime.context_hook.request', side_effect=read):
            result = snapshot({'work': '/fixture'})
        output, _ = build(self.profile, self.payload, {}, fetch=lambda _: result)
        self.assertIn('actual', output['hookSpecificOutput']['additionalContext'])
        self.assertIn('Saved history or a loaded daemon thread does not establish an attached session', output['hookSpecificOutput']['additionalContext'])
        self.assertEqual(result[0]['live_sessions']['sessions'][0]['thread_id'], 'actual')
        self.assertEqual(result[0]['live_sessions']['coverage'], 'observed')
        self.assertEqual(semantic_hash(live), semantic_hash(live | {'observed_at': 2}))
        self.assertNotEqual(semantic_hash(live), semantic_hash(live | {'coverage': 'stale'}))

    def test_complete_registry_pointer_survives_short_context(self):
        context = {'scope': 'work', 'mandate_revision': 1,
                   'followup_registry': {'total': 57, 'by_status': {'open': 25, 'waiting': 32},
                                         'authority': 'derived_evidence_only'},
                   'followups': [{'record_id': 10, 'title': 'Review Sam packet', 'status': 'unknown'}],
                   'findings': []}
        def read(path, scope, tool, **kwargs):
            return context if tool == 'team_context' else {'scope': scope, 'sources': []}
        with patch('team_runtime.context_hook.request', side_effect=read):
            result = snapshot({'work': '/fixture'})
        self.assertEqual(result[0]['followup_registry']['total'], 57)
        self.assertEqual(result[0]['followup_registry']['omitted'], 56)
        self.assertEqual(result[0]['followup_registry']['overview'][0]['title'], 'Review Sam packet')
        output, _ = build(self.profile, self.payload, {}, fetch=lambda _: result)
        text = output['hookSpecificOutput']['additionalContext']
        self.assertIn('"collection":"followups"', text)
        self.assertIn('next_before', text)
        self.assertIn('does not mean a worker is running', text)
        self.assertIn('not full reconciliation', text)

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
            self.assertLessEqual(kwargs['timeout'],.8)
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

    def test_cli_deduplicates_unchanged_projection_and_rehydrates_after_failure(self):
        profile=self.root/'profile.json';profile.write_text(json.dumps(self.profile))
        def read(path,scope,tool,**kwargs):
            return {'scope':scope,'mandate_revision':1,'commitments':[
                {'record_id':1,'commitment_id':'c1','text':'Complete source review','status':'open','source_ref':'turn:1'}]} if tool=='team_context' else {'scope':scope,'sources':[]}
        def invoke():
            output=io.StringIO()
            with patch('sys.stdin',io.StringIO(json.dumps(self.payload))),patch('sys.stdout',output):
                self.assertEqual(main(profile),0)
            return json.loads(output.getvalue())
        with patch('team_runtime.context_hook.request',side_effect=read):
            first=invoke();second=invoke()
            self.assertIn('Complete source review',first['hookSpecificOutput']['additionalContext'])
            self.assertEqual(second['hookSpecificOutput']['additionalContext'],'Desk, command and memory guidance from session start still apply. Persistent memory unchanged since the previous snapshot.')
            with patch('team_runtime.context_hook.semantic_hash',side_effect=ValueError('broken hook')):
                self.assertIn('unavailable',invoke()['systemMessage'])
            receipt=json.loads((self.root/'receipts'/f'{SESSION}.json').read_text())
            self.assertEqual(receipt['status'],'failed')
            self.assertIn('Complete source review',invoke()['hookSpecificOutput']['additionalContext'])

    def test_prompt_sends_only_changed_scopes_and_ledger_only_at_start(self):
        self.profile.update(memory_sockets={'work':'/work','personal':'/personal'},
                            command_context={'config':str(self.root/'command.json')},
                            ledger={'path':str(self.root/'ledger.md'),'max_chars':40})
        (self.root/'command.json').write_text(json.dumps({'thread_id':'desk:claude:'+SESSION}))
        (self.root/'ledger.md').write_text('Active: migration verification. '+'x'*100)
        scopes=[{'scope':'work','availability':'available','mandate_revision':1,'records':{'decisions':[{'value':'Ship A'}]}},
                {'scope':'personal','availability':'available','mandate_revision':0,'records':{'commitments':[{'text':'Dentist'}]}}]
        start=dict(self.payload,hook_event_name='SessionStart',source='compact')
        first,receipt=build(self.profile,start,{},fetch=lambda _:copy.deepcopy(scopes))
        text=first['hookSpecificOutput']['additionalContext']
        self.assertIn('Active: migration verification',text)
        self.assertIn('ledger truncated',text)
        self.assertIn('Dentist',text)
        scopes[0]['records']['decisions'][0]['value']='Ship B'
        delta,receipt=build(self.profile,self.payload,{},fetch=lambda _:copy.deepcopy(scopes),previous=receipt)
        text=delta['hookSpecificOutput']['additionalContext']
        self.assertIn('Ship B',text)
        self.assertNotIn('Dentist',text)
        self.assertNotIn('Desk presentation guidance',text)
        self.assertNotIn('migration verification',text)
        self.assertEqual(receipt['unchanged_scopes'],['personal'])
        quiet,_=build(self.profile,self.payload,{},fetch=lambda _:copy.deepcopy(scopes),previous=receipt)
        self.assertIn('Persistent memory unchanged',quiet['hookSpecificOutput']['additionalContext'])
        other=dict(start,session_id='00000000-0000-4000-8000-000000000009')
        elsewhere,_=build(self.profile,other,{},fetch=lambda _:copy.deepcopy(scopes))
        self.assertNotIn('migration verification',elsewhere['hookSpecificOutput']['additionalContext'])

    def test_crowded_start_degrades_instead_of_failing_and_resends_trimmed_scopes(self):
        self.profile.update(memory_sockets={'work':'/work','personal':'/personal'}, hook_context_limit=6000,
                            command_context={'config':str(self.root/'command.json')},
                            ledger={'path':str(self.root/'ledger.md'),'max_chars':1500})
        (self.root/'command.json').write_text(json.dumps({'thread_id':'desk:claude:'+SESSION}))
        (self.root/'ledger.md').write_text('Active work. '+'y'*1500)
        scaffolding={'followup_registry':{'total':9,'coverage':{'note':'c'*400}},
                     'unanalysed_evidence':{'total':3,'records':[{'messages':['m'*300]}]}}
        scopes=[{'scope':'work','availability':'available','mandate_revision':1,'records':{'decisions':[{'value':'d'*900} for _ in range(4)]},**scaffolding},
                {'scope':'personal','availability':'available','mandate_revision':0,'records':{'commitments':[{'text':'Appointment 3pm'}]},**scaffolding}]
        start=dict(self.payload,hook_event_name='SessionStart',source='compact')
        first,receipt=build(self.profile,start,{},fetch=lambda _:copy.deepcopy(scopes))
        self.assertLessEqual(receipt["bytes"],6000)
        self.assertIn('Active work',first['hookSpecificOutput']['additionalContext'])
        self.assertIn('detail_omitted_from_hook',first['hookSpecificOutput']['additionalContext'])
        self.assertIn('Appointment 3pm',first['hookSpecificOutput']['additionalContext'])
        self.assertEqual(receipt['trimmed_scopes'],['work'])
        self.assertNotIn('work',receipt['scope_hashes'])
        later,receipt=build(self.profile,self.payload,{},fetch=lambda _:copy.deepcopy(scopes),previous=receipt)
        self.assertEqual(receipt['unchanged_scopes'],['personal'])
        self.assertIn('"scope":"work"',later['hookSpecificOutput']['additionalContext'])

    def test_any_build_failure_tells_the_session_its_memory_is_missing(self):
        (self.root/'profile.json').write_text(json.dumps(self.profile))
        stdout=io.StringIO()
        with patch('team_runtime.context_hook.build',side_effect=RuntimeError('socket gone')), \
                patch('sys.stdin',io.StringIO(json.dumps(self.payload))), patch('sys.stdout',stdout):
            self.assertEqual(main(str(self.root/'profile.json')),0)
        output=json.loads(stdout.getvalue())
        self.assertIn('unavailable',output['hookSpecificOutput']['additionalContext'])
        receipt=json.loads((self.root/'receipts'/(SESSION+'.json')).read_text())
        self.assertEqual(receipt['status'],'failed')
        self.assertIn('socket gone',receipt['error'])

    def test_native_fragments_are_separate_and_revision_changes_only_own_scope(self):
        self.profile.update(native_context_projections_v1=True,memory_sockets={'work':'/work','personal':'/personal'})
        scopes=[{'scope':'work','availability':'available','mandate_revision':1,'oldest_success_at':10,
                 'analysis':{'latest_provider_failure':{'at':10,'error':'provider timeout'}},
                 'records':{'decisions':[{'value':'Appointment 12:47','authority':'authenticated_user','evidence_ref':'turn:2'}]}},
                {'scope':'personal','availability':'available','mandate_revision':0,'records':{'commitments':[{'text':'Personal commitment'}]}}]
        first,receipt=build(self.profile,self.payload,{},fetch=lambda _:copy.deepcopy(scopes))
        specific=first['hookSpecificOutput']
        self.assertTrue(specific['additionalContext'].startswith('Desk presentation guidance'))
        self.assertIn('not a new user request',specific['additionalContext'])
        self.assertEqual(len(specific['contextProjections']),2)
        self.assertNotIn('Desk presentation',json.dumps(specific['contextProjections']))
        scopes[0]['oldest_success_at']=20
        scopes[0]['analysis']['latest_provider_failure']['at']=20
        duplicate,other=build(self.profile,self.payload,{},fetch=lambda _:copy.deepcopy(scopes),previous=receipt)
        self.assertEqual(duplicate['hookSpecificOutput']['contextProjections'],[])
        self.assertEqual(other['semantic_sha256'],receipt['semantic_sha256'])
        scopes[0]['records']['decisions'][0]['value']='Appointment cancelled'
        changed,latest=build(self.profile,self.payload,{},fetch=lambda _:copy.deepcopy(scopes),previous=other)
        fragment=changed['hookSpecificOutput']['contextProjections']
        self.assertEqual(len(fragment),1)
        self.assertEqual(fragment[0]['sourceKey'],'jev.persistent-context.work.v1')
        self.assertIn('Appointment cancelled',fragment[0]['content'])
        self.assertNotEqual(fragment[0]['generation'],specific['contextProjections'][0]['generation'])
        self.assertNotIn('Appointment cancelled',json.dumps(latest))

    def test_native_compact_resume_and_source_recovery_force_rehydration(self):
        self.profile['native_context_projections_v1']=True
        scope={'scope':'work','availability':'available','records':{'commitments':[{'text':'Still open'}]}}
        _,receipt=build(self.profile,self.payload,{},fetch=lambda _:[copy.deepcopy(scope)])
        for source in ('startup','resume','compact'):
            output,_=build(self.profile,{**self.payload,'hook_event_name':'SessionStart','source':source},{},
                           fetch=lambda _:[copy.deepcopy(scope)],previous=receipt)
            self.assertEqual(len(output['hookSpecificOutput']['contextProjections']),1)
        failure,failed=build(self.profile,{**self.payload,'hook_event_name':'SessionStart','source':'compact'},{},
                            fetch=lambda _:[{'scope':'work','availability':'unavailable'}],previous=receipt)
        self.assertEqual(failure['hookSpecificOutput']['contextProjections'],[])
        self.assertIn('previous projection',failure['hookSpecificOutput']['additionalContext'])
        self.assertEqual(failed['projection_generations'],{})
        recovery,_=build(self.profile,self.payload,{},fetch=lambda _:[copy.deepcopy(scope)],previous=failed)
        self.assertEqual(len(recovery['hookSpecificOutput']['contextProjections']),1)
        self.assertIn('refreshed',recovery['hookSpecificOutput']['additionalContext'])

    def test_working_overview_keeps_current_authority_and_evidence_across_scopes(self):
        memory=self.root/'memory';memory.mkdir()
        self.profile.update(working_memory=str(memory),native_context_projections_v1=True,
                            memory_sockets={scope:'/'+scope for scope in ('work','personal','jev')})
        for scope in self.profile['memory_sockets']:
            (memory/(scope+'-brief.json')).write_text(json.dumps({'scope':scope,'mandate_revision':1,
                'facts':[{'text':scope+' owner continues existing work','evidence_refs':['session:'+scope]}]}))
        scopes=[{'scope':scope,'availability':'available','mandate_revision':1,'records':{
                    'decisions':[{'record_id':1,'key':'clinic_time','value':'12:47 PM','authority':'authenticated_user',
                                  'evidence_ref':'turn:correction','revision':2,'supersedes':'old-time'}],
                    'commitments':[{'record_id':2,'text':scope+' current commitment','source_ref':'turn:commitment','status':'open'}]},
                 'totals':{'decisions':1,'commitments':1},'omitted':{}} for scope in self.profile['memory_sockets']]
        output,_=build(self.profile,self.payload,{},fetch=lambda _:copy.deepcopy(scopes))
        fragments=output['hookSpecificOutput']['contextProjections']
        self.assertEqual(len(fragments),3)
        for scope,fragment in zip(self.profile['memory_sockets'],fragments):
            text=fragment['content']
            self.assertIn(scope+' current commitment',text)
            self.assertIn('session:'+scope,text)
            self.assertIn('turn:correction',text)
            self.assertIn('authenticated_user',text)
            self.assertIn('old-time',text)
        self.assertIn('Current user corrections override synthesis',output['hookSpecificOutput']['additionalContext'])

    def test_native_missing_memory_never_emits_empty_replacement(self):
        memory=self.root/'memory';memory.mkdir()
        self.profile.update(working_memory=str(memory),native_context_projections_v1=True)
        output,receipt=build(self.profile,self.payload,{},fetch=lambda _:[{'scope':'work','availability':'available'}])
        self.assertEqual(output['hookSpecificOutput']['contextProjections'],[])
        self.assertIn('unavailable for scopes work',output['hookSpecificOutput']['additionalContext'])
        self.assertEqual(receipt['projection_generations'],{})

    def test_stdout_failure_does_not_commit_delivery_dedup(self):
        profile=self.root/'profile.json';profile.write_text(json.dumps(self.profile))
        class BrokenOutput(io.StringIO):
            def flush(self):
                raise BrokenPipeError('closed')
        with patch('sys.stdin',io.StringIO(json.dumps(self.payload))),patch('sys.stdout',BrokenOutput()),patch('team_runtime.context_hook.request',side_effect=OSError):
            self.assertEqual(main(profile),1)
        receipt=json.loads((self.root/'receipts'/f'{SESSION}.json').read_text())
        self.assertEqual(receipt,{'session_id':SESSION,'status':'failed'})

    def test_source_expiry_changes_projection_without_poll_timestamp_noise(self):
        self.profile.update(native_context_projections_v1=True,source_freshness_seconds=600)
        scope={'scope':'work','availability':'available','source_health_complete':True,
               'oldest_success_at':time.time()-10,'records':{}}
        first,receipt=build(self.profile,self.payload,{},fetch=lambda _:[scope])
        self.assertIn('"source_freshness":"recent"',first['hookSpecificOutput']['contextProjections'][0]['content'])
        scope['oldest_success_at']=time.time()-5
        output,receipt=build(self.profile,self.payload,{},fetch=lambda _:[scope],previous=receipt)
        self.assertEqual(output['hookSpecificOutput']['contextProjections'],[])
        scope['oldest_success_at']=time.time()-700
        output,_=build(self.profile,self.payload,{},fetch=lambda _:[scope],previous=receipt)
        self.assertIn('"source_freshness":"stale"',output['hookSpecificOutput']['contextProjections'][0]['content'])

    def test_identical_brief_and_seed_facts_do_not_repeat(self):
        memory=self.root/'memory';memory.mkdir();self.profile['working_memory']=str(memory)
        for kind in ('brief','seed'):
            (memory/('work-'+kind+'.json')).write_text(json.dumps({'scope':'work',
                'facts':[{'text':'Unique broad overview fact','evidence_refs':['source:original']}]}))
        output,_=build(self.profile,self.payload,{},fetch=lambda _:[{'scope':'work','availability':'available'}])
        self.assertEqual(output['hookSpecificOutput']['additionalContext'].count('Unique broad overview fact'),1)

    def test_authority_and_notice_survive_worker_diagnostic_pressure(self):
        context={'scope':'work','mandate_revision':2,
            'decisions':[{'record_id':1,'decision_id':'new-time','key':'appointment','value':'12:47 PM',
                          'authority':'authenticated_user','revision':2,'evidence_ref':'turn:correction','supersedes':'old-time'}],
            'user_intents':[{'record_id':2,'intent_id':'user-intent','text':'Keep the current session. '*100,
                             'source_ref':'native:exact-thread:exact-turn:exact-item','principal_id':'logan','mandate_revision':2}],
            'commitments':[{'record_id':3,'commitment_id':'c1','text':'Other project still matters','source_ref':'turn:3','status':'open'}],
            'result_inbox':[{'record_id':4,'notice_id':'notice-reviewed','supervision_id':'run1','kind':'result','status':'pending','summary':'Reviewed result ready'}],
            'supervised_runs':[{'record_id':5+i,'supervision_id':'run'+str(i),'status':'running','attention':'quiet'} for i in range(8)],
            'findings':[{'record_id':20+i,'finding_id':'f'+str(i),'text':'Routine diagnostic '*1000} for i in range(8)]}
        with patch('team_runtime.context_hook.request',side_effect=lambda path,scope,tool,**kw: context if tool=='team_context' else {'scope':scope,'sources':[]}):
            projected=snapshot({'work':'/work'})[0]
        records=projected['records']
        self.assertEqual(records['decisions'][0]['value'],'12:47 PM')
        self.assertEqual(records['user_intents'][0]['source_ref'],'native:exact-thread:exact-turn:exact-item')
        self.assertEqual(records['user_intents'][0]['principal_id'],'logan')
        self.assertTrue(records['user_intents'][0]['content_omitted'])
        self.assertEqual(records['commitments'][0]['text'],'Other project still matters')
        self.assertEqual(records['result_inbox'][0]['notice_id'],'notice-reviewed')
        self.assertLessEqual(len(json.dumps(records,separators=(',',':'))),2500)

    def test_current_correction_is_separate_from_stale_brief(self):
        memory=self.root/'memory';memory.mkdir();self.profile['working_memory']=str(memory)
        (memory/'work-brief.json').write_text(json.dumps({'scope':'work','mandate_revision':1,
            'facts':[{'text':'Historical appointment 10 AM','evidence_refs':['mail:old']},
                     {'text':'Separate project owner Kevelin','owner_id':'kevelin','evidence_refs':['session:other-project']}]}))
        scope={'scope':'work','availability':'available','mandate_revision':2,
               'records':{'decisions':[{'value':'12:47 PM','authority':'authenticated_user','evidence_ref':'turn:correction'}]}}
        output,_=build(self.profile,self.payload,{},fetch=lambda _:[scope])
        text=output['hookSpecificOutput']['additionalContext']
        data=json.loads(text[text.index('{"snapshot_id"'):])
        self.assertEqual(data['scopes'][0]['records']['decisions'][0]['value'],'12:47 PM')
        brief=next(entry for entry in data['working_memory'] if entry['kind']=='brief')
        self.assertEqual(brief['freshness'],'older_mandate')
        self.assertEqual(brief['authority'],'fallible_analyst_brief')
        self.assertEqual(brief['facts'][1]['owner_id'],'kevelin')
        self.assertIn('use the current decision',data['working_memory_note'])

    def test_native_current_shape_fits_and_keeps_broad_overview(self):
        memory=self.root/('synthetic-working-memory-'+'x'*70);memory.mkdir()
        self.profile.update(working_memory=str(memory),native_context_projections_v1=True,
                            memory_sockets={scope:'/private/'+scope+'-monitor/control.sock' for scope in ('jev','work','personal')})
        counts={'jev':(0,7),'work':(19,6),'personal':(1,10)}
        for scope,(seed_count,brief_count) in counts.items():
            for kind,count in (('seed',seed_count),('brief',brief_count)):
                facts=[{'text':f'{scope} project {i}, owner {i}, current dependency. '+('Source-backed detail. '*24),
                        'evidence_refs':[f'source:{scope}:{i}:{ref}:'+('r'*70) for ref in range(3)]} for i in range(count)]
                (memory/(scope+'-'+kind+'.json')).write_text(json.dumps({'scope':scope,'updated_at':100,
                    'mandate_revision':2,'facts':facts,'gaps':[{'text':'Analysis incomplete'}]}))
        scopes=[]
        for scope in self.profile['memory_sockets']:
            records={'decisions':[{'record_id':1,'value':'Current corrected appointment 12:47',
                                  'authority':'authenticated_user','evidence_ref':'turn:correction','revision':2}],
                     'user_intents':[{'record_id':2,'text_preview':'Preserve the exact existing thread. '*4,
                                     'content_omitted':True,'source_ref':'native:exact-thread:turn:item:'+('a'*100),
                                     'principal_id':'logan','mandate_revision':2}],
                     'commitments':[{'record_id':3,'text':scope+' cross-project commitment','source_ref':'turn:commitment','status':'open'}]}
            pending=[{'record_id':10+i,'source_id':'synthetic-source-'+('s'*25),'accepted_at':100.123,
                      'content_omitted':True} for i in range(8)]
            pending[-1]['messages']=[{'id':'changed-message','subject':'New appointment evidence'}]
            scopes.append({'scope':scope,'availability':'available','mandate_revision':2,'source_errors':1,
                'source_health_complete':True,'oldest_success_at':100,'records':records,
                'totals':{name:259 if name=='user_intents' else len(records.get(name,[])) for name in
                          ('decisions','user_intents','commitments','result_inbox','supervised_runs')},
                'omitted':{'decisions':0,'user_intents':258,'commitments':0,'result_inbox':0,'supervised_runs':0},
                'analysis':{'pending_by_role':{'awareness':259,'task_coordination':259},
                            'latest_finding_at':100,'latest_provider_failure':{'at':200,'error':'synthetic analyzer failure '+('e'*100)}},
                'unanalysed_evidence':{'collection':'pending_events','records':pending,'total':259,'omitted':251}})
        original=copy.deepcopy(scopes)
        output,receipt=build(self.profile,self.payload,{},fetch=lambda _:scopes)
        specific=output['hookSpecificOutput']
        self.assertLessEqual(receipt['bytes'],12000)
        self.assertEqual(specific['additionalContext'].count('Persistent memory snapshot'),1)
        self.assertEqual(len(specific['contextProjections']),3)
        included={}
        for fragment in specific['contextProjections']:
            data=json.loads(fragment['content']);scope=data['scopes'][0];name=scope['scope']
            self.assertNotIn('Persistent memory snapshot',fragment['content'])
            self.assertEqual(scope['records']['decisions'][0]['value'],'Current corrected appointment 12:47')
            self.assertEqual(scope['records']['user_intents'][0]['principal_id'],'logan')
            self.assertIn(name+' cross-project commitment',fragment['content'])
            self.assertEqual(len(scope['unanalysed_evidence']['records']),2)
            self.assertIn('New appointment evidence',json.dumps(scope['unanalysed_evidence']))
            self.assertEqual(scope['unanalysed_evidence']['omitted'],257)
            brief=next(entry for entry in data['working_memory'] if entry['kind']=='brief')
            included[name]=len(brief['facts'])
            self.assertTrue(all(fact.get('content_omitted') for fact in brief['facts']))
            self.assertTrue(all('record_index' in fact for fact in brief['facts']))
            self.assertEqual(len(brief['source_revision']),64)
        self.assertGreaterEqual(included['work'],2)
        self.assertGreaterEqual(included['personal'],2)
        self.assertGreaterEqual(included['jev'],1)
        self.assertEqual(scopes,original)
        self.assertNotIn('Current corrected appointment',json.dumps(receipt))
        repeat,_=build(self.profile,self.payload,{},fetch=lambda _:scopes,previous=receipt)
        self.assertEqual(repeat['hookSpecificOutput']['contextProjections'],[])
        self.assertEqual(repeat['hookSpecificOutput']['additionalContext'],'Desk presentation guidance')
        path=memory/'work-brief.json';document=json.loads(path.read_text())
        document['facts'][-1]['text']+=' A new source revision outside the shown preview.'
        path.write_text(json.dumps(document))
        changed,_=build(self.profile,self.payload,{},fetch=lambda _:scopes,previous=receipt)
        self.assertEqual([fragment['sourceKey'] for fragment in changed['hookSpecificOutput']['contextProjections']],
                         ['jev.persistent-context.work.v1'])


if __name__=='__main__':unittest.main()
