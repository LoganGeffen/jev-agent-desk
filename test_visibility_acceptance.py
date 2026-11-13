import sqlite3
import unittest

from team_runtime import followups, memory


class VisibilityAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        followups.create_schema(self.db)

    def unit(self, ref, date, origin='thread:one'):
        return {'ref':ref, 'origin_ref':origin, 'source_at':date, 'source_record_ref':'source_events:1',
                'text':'Fixture evidence', 'date_basis':'original_message_time', 'content_omitted':False}

    def update(self, key, ref, *, status='unknown', owner=None, refs=None):
        return {'key':key, 'origin_ref':'thread:one', 'title':'Retained planning candidate '+key,
                'owner':owner, 'owner_confidence':'explicit' if owner else 'unknown', 'status':status,
                'next_check':'Inspect original evidence', 'evidence_refs':refs or [ref],
                'closure_evidence':[ref] if status=='closed' else [], 'state_ref':ref,
                'supersedes':None, 'reopen':False}

    def test_all_pages_keep_closed_and_unresolved_candidates(self):
        for i in range(47):
            unit=self.unit('ref:'+str(i),100+i)
            update=self.update('candidate-'+str(i),unit['ref'],status='closed' if i%3==0 else 'unknown')
            followups.apply(self.db,'work','commit:'+str(i),[update],[unit],1000+i)
        found=[]; before=None
        while True:
            page=memory.page(self.db,'work','followups',before=before,limit=7,current_only=True)
            self.assertEqual(page['total_matching'],47)
            self.assertTrue(page['records'])
            found.extend(page['records'])
            following=page['next_before']
            if following is None:break
            if before is not None:self.assertLess(following,before)
            before=following
        self.assertEqual(len(found),47)
        self.assertEqual(len({r['record_id'] for r in found}),47)
        self.assertEqual(sum(r['status']=='closed' for r in found),16)
        self.assertTrue(all(r['authority']=='derived_evidence_only' for r in found))

    def test_late_historical_state_cannot_borrow_new_supporting_timestamp(self):
        old=self.unit('old-owner',100)
        current=self.unit('current-owner',300)
        fresh=self.unit('fresh-unrelated-support',500)
        followups.apply(self.db,'work','new',[self.update('quote','current-owner',owner='Mira')],[current],1000)
        late=self.update('quote','old-owner',owner='Logan',refs=['old-owner','fresh-unrelated-support'])
        followups.apply(self.db,'work','late',[late],[old,fresh],2000)
        row=dict(self.db.execute('select * from followups').fetchone())
        self.assertEqual(row['owner'],'Mira')
        self.assertEqual(row['source_at'],300)
        history=self.db.execute('select outcome from followup_history order by rowid desc').fetchone()[0]
        self.assertEqual(history,'ignored_older_or_undated')

    def test_document_modification_time_is_not_new_ownership_evidence(self):
        current=self.unit('current-owner',300)
        document=self.unit('document-copy',500)
        document['date_basis']='document_modified_time_not_request_date'
        followups.apply(self.db,'work','new',[self.update('quote','current-owner',owner='Mira')],[current],1000)
        followups.apply(self.db,'work','doc',[self.update('quote','document-copy',owner='Logan')],[document],2000)
        row=dict(self.db.execute('select * from followups').fetchone())
        self.assertEqual(row['owner'],'Mira')
        self.assertEqual(row['source_at'],300)

    def test_late_request_does_not_reopen_closed_work(self):
        completed=self.unit('completion',300)
        request=self.unit('old-request',100)
        followups.apply(self.db,'work','new',[self.update('contract','completion',status='closed')],[completed],1000)
        late=self.update('contract','old-request',status='open')
        late['reopen']=True
        followups.apply(self.db,'work','late',[late],[request],2000)
        row=dict(self.db.execute('select * from followups').fetchone())
        self.assertEqual(row['status'],'closed')
        self.assertEqual(row['source_at'],300)
        self.assertEqual(row['updated_at'],1000)


if __name__=='__main__':unittest.main()
