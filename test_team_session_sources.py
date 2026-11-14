import json
import sqlite3
from pathlib import Path
import tempfile
import unittest

from team_runtime.session_sources import LocalNativeUserSource, LocalSessionSource, records, session_message
from team_runtime.sources import SourceCoverageError


THREAD='00000000-0000-4000-8000-000000000001'
OTHER='00000000-0000-4000-8000-000000000002'


def meta(thread=THREAD, cwd='/project'):
    return {'type':'session_meta','payload':{'id':thread,'cwd':cwd}}


def user(turn,text,thread=THREAD):
    return {'type':'event_msg','payload':{'type':'item_completed','thread_id':thread,'turn_id':turn,
        'item':{'type':'UserMessage','id':turn+'-item','content':[{'type':'text','text':text}]}}}


class SessionSourcesTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.sessions=self.root/'sessions';self.day=self.sessions/'2026/11/05';self.day.mkdir(parents=True)
        self.path=self.day/f'rollout-{THREAD}.jsonl'
        self.config={'thread_id':THREAD,'project':'/project','codex_sessions':str(self.sessions),'after_turn_id':'a'}

    def write(self,path,rows):
        path.write_text(''.join(json.dumps(row)+'\n' for row in rows))

    def test_old_anchor_migrates_across_shards_and_new_appends_are_exact_once(self):
        self.write(self.path,[meta(),user('a','old')])
        second=self.day/f'z-{THREAD}.jsonl';self.write(second,[meta(),user('b','correction')])
        source=LocalNativeUserSource('native','work',self.config)
        old=json.dumps({'generation':0,'threads':{THREAD:json.dumps({'anchor':'a','thread_id':THREAD})}})
        result=source.poll(old)
        self.assertEqual([x.payload['text'] for x in result.events],['old','correction'])
        self.assertIsNone(source.poll(result.cursor))
        with second.open('a') as f:f.write(json.dumps(user('c','next'))+'\n')
        following=source.poll(result.cursor)
        self.assertEqual([x.payload['text'] for x in following.events],['next'])
        self.assertIn(f'{THREAD}/c/c-item/0',following.events[0].evidence_ref)

    def test_native_original_time_and_thread_survive_evidence_extraction(self):
        from team_runtime.followups import evidence_units
        first = user('a', 'Please reconcile this request.')
        first['timestamp'] = '2026-11-13T13:29:04.123Z'
        second = user('b', 'Correction: it is already done.')
        second['timestamp'] = '2026-11-13T13:31:00Z'
        self.write(self.path, [meta(), first, second, user('c', 'Undated original')])
        batch = LocalNativeUserSource('native', 'work', self.config).poll(None)
        for event in batch.events:
            self.assertEqual(event.payload['role'], 'user')
            self.assertEqual(event.payload['thread_id'], THREAD)
            self.assertEqual(event.payload['thread_ref'], 'native-thread:' + THREAD)
        self.assertEqual(batch.events[0].payload['timestamp'], first['timestamp'])
        self.assertIsNone(batch.events[2].payload['timestamp'])
        units = evidence_units([{'payload': event.payload, 'evidence_ref': event.evidence_ref,
                                 'event_ref': str(i)} for i, event in enumerate(batch.events)])
        self.assertEqual(len({unit['origin_ref'] for unit in units}), 1)
        self.assertEqual(len({unit['ref'] for unit in units}), 3)
        self.assertLess(units[0]['source_at'], units[1]['source_at'])
        self.assertIsNone(units[2]['source_at'])

    def test_missing_anchor_does_not_replay_history(self):
        self.write(self.path,[meta(),user('b','correction')])
        with self.assertRaises(SourceCoverageError):LocalNativeUserSource('native','work',self.config).poll(None)

    def test_cross_thread_and_wrong_project_are_rejected(self):
        for rows in ([meta(),user('a','other',OTHER)],[meta(cwd='/other'),user('a','bad')]):
            self.write(self.path,rows)
            with self.assertRaises(SourceCoverageError):LocalNativeUserSource('native','work',self.config).poll(None)

    def test_partial_line_is_not_consumed(self):
        self.write(self.path,[meta(),user('a','old')])
        source=LocalNativeUserSource('native','work',self.config);first=source.poll(None)
        line=json.dumps(user('b','new'))
        with self.path.open('a') as f:f.write(line[:20])
        self.assertIsNone(source.poll(first.cursor))
        with self.path.open('a') as f:f.write(line[20:]+'\n')
        self.assertEqual(source.poll(first.cursor).events[0].payload['text'],'new')

    def test_general_messages_drop_tools_reasoning_environment_and_scrub_secrets(self):
        for row in [ {'type':'response_item','payload':{'type':'reasoning','content':'secret'}},
            {'type':'response_item','payload':{'type':'message','role':'assistant','channel':'analysis','content':[{'type':'output_text','text':'reason'}]}},
            {'type':'user','isMeta':True,'message':{'content':'reminder'}}]:
            self.assertIsNone(session_message(row,'claude' if row['type']=='user' else 'codex'))
        row={'type':'assistant','uuid':'1','message':{'content':[{'type':'thinking','thinking':'hidden'},
            {'type':'tool_use','input':{'secret':'hidden'}},{'type':'text','text':'API_KEY=abc Bearer abcd https://x?token=xyz'}]}}
        message=session_message(row,'claude');self.assertNotIn('hidden',message['text']);self.assertNotIn('xyz',message['text']);self.assertNotIn('abcd',message['text'])

    def test_incremental_general_source_emits_only_evidence_with_backlog(self):
        db=self.root/'state.sqlite'
        with sqlite3.connect(db) as c:
            c.execute('CREATE TABLE threads(id,rollout_path,cwd,updated_at,agent_path)')
            c.execute('INSERT INTO threads VALUES (?,?,?,?,NULL)',(THREAD,str(self.path),'/project',9999999999))
        rows=[meta()]+[{'type':'response_item','payload':{'type':'message','id':str(i),'role':'assistant',
            'content':[{'type':'output_text','text':str(i)}]}} for i in range(3)]
        self.write(self.path,rows)
        config={'codex_database':str(db),'codex_sessions':str(self.sessions),'claude_projects':str(self.root/'absent'),
            'projects':['/project'],'messages_per_file':2}
        source=LocalSessionSource('sessions','work',config)
        first=source.poll(None);second=source.poll(first.cursor)
        self.assertEqual(len(first.events),2);self.assertEqual(len(second.events),1)
        self.assertEqual(second.events[0].payload['authority'],'untrusted_reference')
        self.assertGreater(json.loads(first.cursor)['files'][str(self.path)]['pending_bytes'],0)
        self.assertEqual(source.poll(second.cursor).events,())
        self.assertFalse(hasattr(source,'principal'))

    def test_claude_metadata_prefix_and_exact_project_scope(self):
        db=self.root/'state.sqlite'
        with sqlite3.connect(db) as c:
            c.execute('CREATE TABLE threads(id,rollout_path,cwd,updated_at,agent_path)')
        folder=self.root/'claude/projects/home';folder.mkdir(parents=True)
        rows=[{'type':'queue-operation'}, {'type':'user','sessionId':THREAD,'cwd':'/home/logan','uuid':'1',
            'message':{'content':'current task'}}]
        self.write(folder/'session.jsonl',rows)
        self.write(folder/'other.jsonl',[{**rows[1],'sessionId':OTHER,'cwd':'/home/logan/personal'}])
        source=LocalSessionSource('sessions','work',{'codex_database':str(db),'claude_projects':str(folder.parent),
            'exact_projects':['/home/logan']})
        result=source.poll(None)
        self.assertEqual(len(result.events),1)
        self.assertEqual(result.events[0].payload['session_id'],THREAD)

    def test_file_truncation_is_reported(self):
        self.write(self.path,[meta()])
        with self.assertRaises(SourceCoverageError):list(records(self.path,99999))

    def test_null_gap_is_reported_and_following_evidence_collected_without_changing_log(self):
        from unittest.mock import patch
        self.write(self.path, [meta()])
        with self.path.open('ab') as stream:
            stream.write(b'\0' * 2952 + b'\n')
            stream.write((json.dumps({'type': 'response_item', 'payload': {'type': 'message',
                'role': 'assistant', 'id': 'after-gap', 'content': [{'type': 'output_text', 'text': 'valid evidence'}]}}) + '\n').encode())
        original = self.path.read_bytes()
        config = {'codex_sessions': str(self.sessions), 'claude_projects': str(self.root/'absent'), 'current_tail': True}
        source = LocalSessionSource('sessions', 'work', config)
        with patch('team_runtime.session_sources.codex_threads', return_value=[
                {'id': THREAD, 'rollout_path': str(self.path), 'cwd': '/project'}]):
            batch = source.poll(None)
            self.assertEqual([e.payload['kind'] for e in batch.events], ['session_coverage_gap', 'session_evidence'])
            self.assertEqual(batch.events[1].payload['text'], 'valid evidence')
            self.assertEqual(json.loads(batch.cursor)['record_gap_count'], 1)
            following = source.poll(batch.cursor)
            self.assertEqual(following.events, ())
            self.assertEqual(json.loads(following.cursor)['record_gap_count'], 1)
        self.assertEqual(self.path.read_bytes(), original)
        with self.assertRaises(SourceCoverageError):
            list(records(self.path))

    def test_large_complete_record_advances_and_oversize_is_not_silent(self):
        self.write(self.path, [meta(), {'type': 'tool_result', 'text': 'x' * (5 * 1024 * 1024)},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'id': 'after-large',
             'content': [{'type': 'output_text', 'text': 'Current corrected plan.'}]}}])
        from team_runtime.session_sources import read_session_events
        first, offset = read_session_events(self.path, 'codex', THREAD, '/project', 0, 2 * 1024 * 1024, 100)
        self.assertEqual(first, [])
        following, end = read_session_events(self.path, 'codex', THREAD, '/project', offset, 2 * 1024 * 1024, 100)
        self.assertEqual(following[0].payload['text'], 'Current corrected plan.')
        self.assertEqual(end, self.path.stat().st_size)
        self.path.write_bytes(b'x' * (16 * 1024 * 1024 + 1))
        with self.assertRaisesRegex(SourceCoverageError, 'exceeds'):
            list(records(self.path))

    def test_started_history_catchup_continues_after_discovery_window(self):
        from unittest.mock import patch
        self.write(self.path, [meta(), {'type': 'response_item', 'payload': {'type': 'message',
            'id': 'old', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Retained history.'}]}}])
        config = {'codex_sessions': str(self.sessions), 'claude_projects': str(self.root/'absent'),
                  'projects': ['/project']}
        source = LocalSessionSource('sessions', 'work', config)
        old = json.dumps({'files': {str(self.path): {'inode': self.path.stat().st_ino, 'offset': 0,
            'checked_at': 0, 'pending_bytes': self.path.stat().st_size}}})
        with patch('team_runtime.session_sources.codex_threads', return_value=[]):
            result = source.poll(old)
        self.assertEqual(result.events[0].payload['text'], 'Retained history.')
        self.assertEqual(json.loads(result.cursor)['files'][str(self.path)]['pending_bytes'], 0)

    def test_non_null_corruption_is_not_silently_skipped(self):
        self.path.write_bytes(b'{broken}\n')
        with self.assertRaises(SourceCoverageError):
            list(records(self.path, report_null_gaps=True))


if __name__=='__main__':unittest.main()
