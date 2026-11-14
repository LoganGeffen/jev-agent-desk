import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from team_runtime import TeamRuntime, SourceEvent, UserPrincipal
from team_runtime.models import RoleResult
from team_runtime.scheduler import TeamScheduler
from team_runtime.monitor import ReadSocket
from team_runtime.mcp import request
from team_runtime.native_provider import CodexProvider


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.runtime = TeamRuntime(self.root/'team.db')
        self.addCleanup(self.runtime.close)
        self.user = UserPrincipal('host', True, frozenset({'work', 'personal'}))

    def populate(self, number=1200):
        with self.runtime._transaction() as c:
            c.executemany('INSERT INTO user_intents VALUES (?,?,?,?,?,?,?)',
                [(f'i{i}', 'work', f'original {i} ' + '長'*3000, f'host:{i}', 'host', i, 1) for i in range(number)])
            c.executemany('INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                [(f't{i}', 'work','awareness','job', None,None,0,None,0,'complete',1,1) for i in range(number)])

    def test_large_history_has_bounded_working_and_status_reads_without_deletion(self):
        self.populate()
        with self.runtime._transaction() as c:
            c.executemany('INSERT INTO work_commits VALUES (?,?,?,?,?,?,?,?,?)',
                [(f'w{i}', f't{i}',1,'owner',1,0,'stale_mandate','summary',1) for i in range(1200)])
            c.executemany('INSERT INTO findings VALUES (?,?,?,?,?,?,?,?)',
                [(f'f{i}',f'w{i}',f't{i}','work','長'*3000,json.dumps([f'e:{i}']),1,1) for i in range(1200)])
            c.executemany('INSERT INTO holes VALUES (?,?,?,?,?,?,?,?)',
                [(f'h{i}',f'w{i}',f't{i}','work','長'*3000,json.dumps([f'e:{i}']),1,1) for i in range(1200)])
            c.executemany('INSERT INTO source_cursors VALUES (?,?,?,?)',
                [('work',f's{i}','x'*20000,1) for i in range(100)])
            c.executemany('INSERT INTO source_monitor_status VALUES (?,?,?,?,?,?,?)',
                [('work',f's{i}',1,1,None,1,0) for i in range(100)])
        context = self.runtime.context('work')
        status = self.runtime.status('work')
        self.assertLess(len(json.dumps(context, ensure_ascii=False).encode()), 100000)
        self.assertLess(len(json.dumps(status, ensure_ascii=False).encode()), 350000)
        self.assertEqual(context['context_window']['user_intents']['total_matching'], 1200)
        self.assertTrue(context['context_window']['user_intents']['content_omitted'])
        self.assertIsNotNone(status['context_window']['tasks']['next_before'])
        self.assertEqual(len(self.runtime.user_intents('work')),1200)
        self.assertEqual(status['context_window']['sources_total'],100)
        self.assertEqual(context['context_window']['findings']['total_matching'],1200)
        finding=self.runtime.memory_page('work','findings',query='e:0')['records'][0]
        self.assertEqual(finding['work_status'],'stale_mandate')

    def test_current_grouped_pages_keep_latest_duplicates_and_total_before_cursor(self):
        self.populate(1)
        with self.runtime._transaction() as c:
            c.execute("INSERT INTO work_commits VALUES ('w','t0',1,'owner',1,0,'committed','summary',1)")
            for table, prefix in [('findings', 'f'), ('holes', 'h')]:
                c.executemany(f'INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?)',
                    [(prefix+str(i), 'w', 't0', 'work', text, '[]', 1, 1)
                     for i, text in enumerate(['duplicate', 'other', 'duplicate'])])
        for collection in ('findings', 'holes'):
            first = self.runtime.memory_page('work', collection, current_only=True, limit=1)
            second = self.runtime.memory_page('work', collection, current_only=True, limit=1, before=first['next_before'])
            self.assertEqual(first['total_matching'], 2)
            self.assertEqual(second['total_matching'], 2)
            self.assertEqual(first['records'][0]['record_id'], 3)
            self.assertEqual(second['records'][0]['record_id'], 2)
            self.assertIsNone(second['next_before'])
            self.assertEqual(self.runtime.memory_page('work', collection)['total_matching'], 3)
            exhausted = self.runtime.memory_page('work', collection, current_only=True, before=1)
            self.assertEqual(exhausted['total_matching'], 2)
            self.assertEqual(exhausted['records'], [])
            self.assertNotIn('grouped_total', first['records'][0])

    def test_search_processed_evidence_and_read_exact_original_in_chunks(self):
        text = ' Preserve\n this exact! ' + '長'*12000
        self.runtime.accept_batch('work','mail',None,'1',[SourceEvent('e','m',1,{'body':text},'mail:1')])
        self.runtime.mark_event('e','processed')
        self.assertFalse(self.runtime.context('work')['pending_events'])
        page = self.runtime.memory_page('work','pending_events',query='Preserve exact!')
        self.assertEqual(page['total_matching'],1)
        rowid = page['records'][0]['record_id']
        chunks, offset, version = [], 0, None
        while True:
            part = self.runtime.memory_record('work','pending_events',rowid,offset=offset,version=version)
            self.assertLess(len(json.dumps(part,ensure_ascii=False).encode()),20000)
            chunks.append(part['text'])
            if part['next_offset'] is None: break
            offset, version = part['next_offset'], part['version']
        self.assertEqual(json.loads(''.join(chunks))['payload']['body'],text)
        with self.assertRaises(KeyError): self.runtime.memory_record('personal','pending_events',rowid)
        self.assertEqual(self.runtime.memory_page('personal','pending_events',query='Preserve')['total_matching'],0)

    def test_pagination_has_no_tie_duplicates_or_skips_and_search_is_literal(self):
        self.populate(35)
        first=self.runtime.memory_page('work','user_intents',limit=3)
        with self.runtime._transaction() as c:
            c.execute('INSERT INTO user_intents VALUES (?,?,?,?,?,?,?)',('later','work','later','host:new','host',100,1))
        ids=[r['record_id'] for r in first['records']]
        cursor=first['next_before']
        while cursor is not None:
            page=self.runtime.memory_page('work','user_intents',before=cursor,limit=3)
            ids += [r['record_id'] for r in page['records']]
            cursor=page['next_before']
        self.assertEqual(len(ids),35)
        self.assertEqual(len(set(ids)),35)
        self.assertEqual(self.runtime.memory_page('work','user_intents',query='%')['total_matching'],0)
        for arguments in ({'limit':True},{'limit':21},{'before':False},{'before':2**100},{'query':'a'*201}):
            with self.assertRaises(ValueError): self.runtime.memory_page('work','user_intents',**arguments)

    def test_current_decisions_and_open_commitments_are_the_working_view(self):
        self.runtime.admit_correction(self.user,'work','voice','old','user:old')
        self.runtime.admit_correction(self.user,'work','voice','current','user:now')
        commitment=self.runtime.add_commitment(self.user,'work','finish','user:task')
        self.runtime.close_commitment(self.user,commitment['commitment_id'],1)
        context=self.runtime.context('work')
        self.assertEqual([r['value'] for r in context['decisions']],['current'])
        self.assertFalse(context['commitments'])
        self.assertEqual(self.runtime.memory_page('work','decisions')['total_matching'],2)

    def test_record_continuation_rejects_a_changed_version(self):
        self.runtime.admit_correction(self.user,'work','long','a'*9000,'user:old')
        row=self.runtime.memory_page('work','decisions')['records'][0]
        part=self.runtime.memory_record('work','decisions',row['record_id'])
        self.runtime.admit_correction(self.user,'work','long','new','user:new')
        with self.assertRaises(ValueError):
            self.runtime.memory_record('work','decisions',row['record_id'],offset=part['next_offset'],version=part['version'])

    def test_actual_native_prompt_stays_bounded_for_large_context(self):
        self.populate(200)
        self.runtime.accept_batch('work','source',None,'1',[
            SourceEvent(f'e{i}',f'item{i}',1,{'text':'長'*22000},f'source:{i}') for i in range(8)])
        self.runtime.ensure_responsibility('awareness','work','awareness',300,0)
        task=self.runtime.schedule_due(1)[0]
        context=self.runtime.role_context(task['task_id'])
        class Process:
            returncode=0
            def __init__(self, command, **kwargs):
                self.output=Path(command[command.index('--output-last-message')+1])
            def communicate(process, payload, timeout):
                self.assertLess(len(payload),256*1024)
                data=json.loads(payload.split(b'CONTEXT_JSON:\n',1)[1])
                self.assertEqual(len(data['pending_events']),2)
                self.assertTrue(data['context_window']['user_intents']['content_omitted'])
                process.output.write_text(json.dumps({'summary':'bounded','findings':[],'holes':[]}))
        with patch('team_runtime.native_provider.subprocess.Popen',Process):
            self.assertEqual(CodexProvider().run('awareness',context).summary,'bounded')

    def test_oversized_frozen_event_is_partial_and_other_events_stay_pending(self):
        self.runtime.accept_batch('work','source',None,'1',[
            SourceEvent(f'e{i}',f'item{i}',1,{'text':'長'*22000},f'source:{i}') for i in range(12)])
        self.runtime.ensure_responsibility('awareness','work','awareness',300,0)
        seen=[]
        class Provider:
            def run(self,role,context):
                seen.append(context)
                return RoleResult('bounded observation', followup_reviewed_refs=[unit['ref'] for unit in context.followup_evidence])
        scheduler=TeamScheduler(self.runtime,Provider())
        self.addCleanup(scheduler.close)
        result=scheduler.run_due(1)[0]
        self.assertEqual(len(seen[0].pending_events),2)
        self.assertLess(len(json.dumps(seen[0].__dict__,ensure_ascii=False).encode()),150000)
        self.assertEqual(result['status'],'partial')
        self.assertEqual(result['consumed_events'],len(seen[0].followup_evidence))
        self.assertEqual(len(self.runtime.pending_events('work')),12-result['consumed_events'])
        self.assertIn('full review remains outstanding',self.runtime.holes('work')[0]['description'])
        self.assertTrue(all(r['content_omitted'] for r in seen[0].pending_events))
        for now in range(2,13):
            if not self.runtime.pending_events('work'):
                break
            next_result=scheduler.run_due(now)[0]
            self.assertGreater(next_result['consumed_events'],0)
        self.assertEqual(len(self.runtime.pending_events('work')),0)

    def test_socket_recall_is_scoped_and_rejects_forged_arguments(self):
        self.runtime.record_user_intent(self.user,'personal','private original','host:personal')
        server=ReadSocket(self.runtime,self.root/'monitor.sock','work')
        server.start()
        self.addCleanup(server.stop)
        self.assertEqual(request(server.path,'work','team_recall',{'collection':'user_intents'})['total_matching'],0)
        with self.assertRaises(RuntimeError): request(server.path,'personal','team_recall',{'collection':'user_intents'})
        with self.assertRaises(RuntimeError): request(server.path,'work','team_record',{'collection':'user_intents','record_id':1})
        with self.assertRaises(RuntimeError): request(server.path,'work','team_recall',{'collection':'user_intents','scope':'personal'})
        self.assertTrue(request(server.path,'work','team_status'))


if __name__ == '__main__': unittest.main()
