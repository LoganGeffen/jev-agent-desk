import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from team_runtime.backfill import BackfillLedger, BackfillSource, plan
from team_runtime.connected_sources import ConnectedSource
from team_runtime.runtime import TeamRuntime
from team_runtime.sources import SourceCoverageError
from test_team_connected_content import Client


class BackfillTests(unittest.TestCase):
    def test_drive_backfill_drains_document_beyond_completed_listing(self):
        from team_runtime.followups import evidence_units
        text = 'Earlier discussion. ' * 3000 + 'Return on 17th or 18th depending on training days.'
        config = {'scope': 'work', 'sources': [{'id': 'meeting', 'kind': 'drive',
                  'link_id': 'test', 'account_email': 'owner@test', 'content_limit': 1}]}
        def handler(tool, args):
            if tool == 'google_drive.search':
                return {'results': [{'id': 'meeting', 'url': 'https://example.test/meeting'}]}
            return {'content': text}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'drive.sqlite'
            ledger = BackfillLedger(path, plan(config, 100, 200))
            self.addCleanup(ledger.close)
            client = Client(handler)
            ledger.step(client)
            first = ledger.status()['tasks'][0]
            self.assertEqual(first['status'], 'pending')
            self.assertFalse(first['coverage']['listing_complete'])
            self.assertTrue(first['coverage']['content_gaps'])
            for _ in range(30):
                if not ledger.step(client):
                    break
            self.assertEqual(ledger.status()['tasks'][0]['status'], 'complete')
            events = [json.loads(row[0]) for row in ledger.db.execute('SELECT event FROM spool')]
            documents = [doc for event in events for doc in event['payload'].get('documents', [])]
            recovered = [''] * len(text)
            for doc in documents:
                recovered[doc['content_offset']:doc['content_end']] = doc['text']
            self.assertEqual(''.join(recovered), text)
            units = evidence_units([{'record_id': i + 1, 'payload': event['payload']} for i, event in enumerate(events)])
            self.assertGreater(len(units), 2)
            self.assertEqual(len(units), len({unit['ref'] for unit in units}))
            self.assertTrue(units[0]['content_omitted'])
            self.assertTrue(any('depending on training days' in unit['text'] for unit in units))

    def spec(self):
        return plan({'scope': 'work', 'sources': [{'id': 'mail', 'kind': 'gmail',
            'link_id': 'test', 'account_email': 'owner@test', 'continuous_since': 10000}]}, 100, 200)

    def test_fixed_window_continues_pages_without_fresh_head_or_live_cursor(self):
        queries = []
        def handler(tool, args):
            if tool == 'gmail.search_emails':
                queries.append(args)
                token = args.get('next_page_token', 'first')
                return {'emails': [], 'next_page_token': {'first': 'two', 'two': 'three', 'three': None}[token]}
            self.fail(tool)
        source = ConnectedSource('historical:mail', 'work', self.spec()['tasks'][0]['config'], Client(handler))
        first = source.poll(None)
        self.assertEqual(json.loads(first.cursor)['scan']['cursor'], 'three')
        second = source.poll(first.cursor)
        self.assertEqual(json.loads(second.cursor)['covered_until'], 200)
        self.assertEqual([q.get('next_page_token') for q in queries], [None, 'two', 'three'])
        self.assertTrue(all('after:99 before:200' in q['query'] for q in queries))
        self.assertNotIn('continuous_since', source.config)

    def test_resumable_spool_atomic_idempotent_ingest_and_immutable_bounds(self):
        with tempfile.TemporaryDirectory() as directory:
            spec = self.spec(); path = Path(directory)/'backfill.sqlite'
            client = Client(lambda tool, args: {'emails': [], 'next_page_token': None})
            ledger = BackfillLedger(path, spec)
            ledger.step(client)
            with self.assertRaises(RuntimeError): BackfillLedger(path, spec)
            ledger.close()
            ledger = BackfillLedger(path, spec); self.addCleanup(ledger.close)
            while ledger.step(client): pass
            self.assertTrue(all(t['status']=='complete' for t in ledger.status()['tasks']))
            reader = BackfillSource('history:job', 'work', path)
            runtime = TeamRuntime(Path(directory)/'team.sqlite'); self.addCleanup(runtime.close)
            cursor = None
            while batch := reader.poll(cursor):
                self.assertEqual(runtime.accept_batch('work', reader.source_id, cursor, batch.cursor, batch.events), len(batch.events))
                self.assertEqual(runtime.accept_batch('work', reader.source_id, cursor, batch.cursor, batch.events), 0)
                progress = batch.events[-1].payload['reconciliation_progress']
                self.assertEqual(progress['listing_tasks_complete'], progress['listing_tasks_total'])
                cursor = batch.cursor
            self.assertEqual(progress['remaining_staged'], 0)
            self.assertIsNone(runtime.current_cursor('work', 'mail'))
            self.assertIsNone(reader.poll(cursor))
            self.assertIsNone(runtime.current_cursor('work', 'slack-dms'))

    def test_drafts_are_current_inventory_and_keep_provider_labels_and_dates(self):
        calls=[]
        def handler(tool,args):
            calls.append((tool,args))
            if tool == 'gmail.search_emails':
                return {'emails':[{'id':'draft-msg','thread_id':'thread','labels':['DRAFT'],'email_ts':'2026-11-02T10:00:00Z'}]}
            return {'responses':[{'id':'thread','messages':[{'id':'draft-msg','labels':['DRAFT'],
                'payload':{'mime_type':'text/plain','headers':[{'name':'Date','value':'Mon, 02 Nov 2026 10:00:00 +0000'}],
                           'body':{'content':'Unsent quote draft'}}}]}]}
        task=self.spec()['tasks'][1]
        source=ConnectedSource('historical:drafts','work',task['config'],Client(handler))
        batch=source.poll(None);payload=batch.events[0].payload
        self.assertEqual(calls[0][1]['query'],'in:drafts')
        self.assertEqual(payload['messages'][0]['labels'],['DRAFT'])
        self.assertIn('02 Nov',payload['threads'][0]['messages'][0]['headers']['date'])
        self.assertEqual(payload['threads'][0]['messages'][0]['labels'],['DRAFT'])

    def test_exact_manny_requests_distinct_original_timestamps_and_missing_coverage(self):
        config={'scope':'work','sources':[{'id':'dms','kind':'slack_dms','link_id':'test'}]}
        specification=plan(config,1793332800,1794571200)
        # Separate exact reads are grounded by returned provider message timestamps, never intake time.
        with tempfile.TemporaryDirectory() as directory:
            ledger=BackfillLedger(Path(directory)/'backfill.sqlite',specification);self.addCleanup(ledger.close)
            def handler(tool,args):
                ts=args.get('message_ts')
                if ts:
                    return {'messages':f'=== Message from Manny ===\nMessage TS: {ts}\nExplore schema' if ts.endswith('204359') else 'Unavailable',
                            'pagination_info':'End of results'}
                return {'messages':'','pagination_info':'End of results'}
            client=Client(handler)
            while ledger.step(client):pass
            status=ledger.status()['tasks']
            missing=next(x for x in status if x['source_id'].endswith('920619'))
            self.assertIn('exact_message_not_confirmed',missing['coverage']['content_gaps'])
            events=[json.loads(r[0]) for r in ledger.db.execute('SELECT event FROM spool')]
            units=[u for e in events for u in e['payload'].get('followup_evidence',[])]
            self.assertEqual(units[0]['source_at'],1793720459.204359)
            self.assertEqual(units[0]['ref'],'slack:D07JN4WBWL9:1793720459.204359')
            self.assertTrue(all('historical_reconciliation' in e['payload'] for e in events if e['payload']['kind']!='historical_coverage'))

    def test_failed_read_does_not_advance_cursor_and_records_coverage_error(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger=BackfillLedger(Path(directory)/'backfill.sqlite',self.spec());self.addCleanup(ledger.close)
            def fail(tool,args):raise SourceCoverageError('read failed')
            ledger.step(Client(fail))
            row=ledger.db.execute('SELECT cursor,coverage FROM tasks WHERE attempts=1').fetchone()
            self.assertIsNone(row[0]);self.assertEqual(json.loads(row[1])['last_error'],'SourceCoverageError')
            self.assertEqual(ledger.db.execute('SELECT count(*) FROM spool').fetchone()[0],2)
            event=json.loads(ledger.db.execute('SELECT event FROM spool ORDER BY seq DESC LIMIT 1').fetchone()[0])
            self.assertEqual(event['payload']['backfill_coverage']['state'],'read_failed')

    def test_fixed_slack_provider_page_limit_splits_without_claiming_complete(self):
        config={'kind':'slack_dms','link_id':'test','historical_window':[100,200], 'include_content':True}
        def fail(tool,args):raise SourceCoverageError('connected source page_limit_exceeded')
        batch=ConnectedSource('history','work',config,Client(fail)).poll(None)
        state=json.loads(batch.cursor)
        self.assertEqual(state['scan']['end'],150)
        self.assertFalse(batch.events[0].payload['window_complete'])
        self.assertIn('coverage_gap',batch.events[0].payload)

    def test_hydrated_label_only_change_emits_fresh_evidence(self):
        label = ['DRAFT']
        def handler(tool,args):
            if tool == 'gmail.search_emails': return {'emails':[{'id':'m','thread_id':'t','labels':list(label)}]}
            return {'responses':[{'id':'t','messages':[{'id':'m','labels':list(label),
                'payload':{'mime_type':'text/plain','body':{'content':'same text'}}}]}]}
        config={'kind':'gmail','link_id':'test','account_email':'owner@test','include_content':True,
                'historical_inventory':True,'query':'in:drafts'}
        source=ConnectedSource('drafts','work',config,Client(handler))
        first=source.poll(None);label[:]=['SENT'];second=source.poll(first.cursor)
        self.assertEqual(second.events[0].payload['threads'][0]['messages'][0]['labels'],['SENT'])

    def test_draft_inventory_pagination_resumes_first_pending_page(self):
        tokens=[]
        def handler(tool,args):
            token=args.get('next_page_token');tokens.append(token)
            return {'emails':[], 'next_page_token':{None:'p2','p2':'p3','p3':None}[token]}
        config={'kind':'gmail','link_id':'test','account_email':'owner@test','include_content':True,
                'historical_inventory':True,'query':'in:drafts','pages_per_poll':2}
        source=ConnectedSource('drafts','work',config,Client(handler))
        first=source.poll(None);source.poll(first.cursor)
        self.assertEqual(tokens,[None,'p2','p3'])

    def test_ledger_rejects_changed_bounds_and_source_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'backfill.sqlite';spec=self.spec()
            ledger=BackfillLedger(path,spec);ledger.close()
            with self.assertRaises(ValueError):BackfillLedger(path,{**spec,'end':201})
            with self.assertRaises(SourceCoverageError):BackfillSource('history','personal',path).poll(None)

    def test_bounded_multi_record_drain_keeps_exact_ids_and_one_progress(self):
        from dataclasses import asdict
        from team_runtime.models import SourceEvent
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'spool.sqlite';spec={**self.spec(),'tasks':[]}
            ledger=BackfillLedger(path,spec);self.addCleanup(ledger.close)
            with ledger.db:
                for i in range(18):
                    event=SourceEvent(f'event-{i}',f'item-{i}',1,{'original':i},f'ref-{i}')
                    ledger.db.execute('INSERT INTO spool(event) VALUES (?)',(json.dumps(asdict(event)),))
            expected=[json.loads(r[0]) for r in ledger.db.execute('SELECT event FROM spool ORDER BY seq')]
            reader=BackfillSource('historical','work',path);cursor=None;actual=[];counts=[]
            while batch:=reader.poll(cursor):
                self.assertEqual(batch,reader.poll(cursor))
                self.assertLessEqual(len(json.dumps(asdict(batch)).encode()),65536)
                originals=batch.events[:-1];counts.append(len(originals))
                actual.extend(asdict(e) for e in originals)
                self.assertEqual(batch.events[-1].payload['kind'],'reconciliation_progress')
                progress=batch.events[-1].payload['reconciliation_progress']
                self.assertEqual(progress['consumed_through'],len(actual))
                self.assertEqual(progress['remaining_staged'],len(expected)-len(actual))
                cursor=batch.cursor
            self.assertEqual(counts,[8,8,3]);self.assertEqual(actual,expected)

    def test_byte_bound_stops_before_next_original_without_skipping_it(self):
        from dataclasses import asdict
        from team_runtime.models import SourceEvent
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'spool.sqlite';ledger=BackfillLedger(path,{**self.spec(),'tasks':[]})
            self.addCleanup(ledger.close)
            with ledger.db:
                for i in range(3):
                    e=SourceEvent(str(i),str(i),1,{'text':'x'*32000},'ref')
                    ledger.db.execute('INSERT INTO spool(event) VALUES (?)',(json.dumps(asdict(e)),))
            reader=BackfillSource('historical','work',path);cursor=None;ids=[]
            while batch:=reader.poll(cursor):
                self.assertLessEqual(len(json.dumps(asdict(batch)).encode()),65536)
                ids.extend(e.event_id for e in batch.events[:-1]);cursor=batch.cursor
            self.assertEqual(ids[1:],['0','1','2'])

    def test_oversized_original_is_explicit_gap_and_never_skipped(self):
        from dataclasses import asdict
        from team_runtime.models import SourceEvent
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'spool.sqlite';ledger=BackfillLedger(path,{**self.spec(),'tasks':[]})
            self.addCleanup(ledger.close)
            with ledger.db:
                e=SourceEvent('large','large',1,{'text':'x'*65536},'ref')
                ledger.db.execute('INSERT INTO spool(event) VALUES (?)',(json.dumps(asdict(e)),))
            reader=BackfillSource('historical','work',path);first=reader.poll(None)
            self.assertEqual(len(first.events),2)
            with self.assertRaisesRegex(SourceCoverageError,'cursor unchanged'):reader.poll(first.cursor)
            self.assertEqual(reader.poll(None),first)
