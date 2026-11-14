import json
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import io

from team_runtime import TeamRuntime, SourceEvent
from team_runtime.followups import apply as apply_followups, evidence_units
from team_runtime.followup_classification import apply, counts
from team_runtime.review_followups import prepare


class CandidateReviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.runtime = TeamRuntime(Path(folder.name)/'db'); self.addCleanup(self.runtime.close)
        self.db = self.runtime.connection
        self.runtime.accept_batch('work','source',None,'1',[SourceEvent('event','item',1,
            {'text':'Please review the received packet', 'timestamp':'2026-11-13T12:00:00Z'},'original:request')])
        event = dict(self.db.execute('SELECT rowid AS record_id,* FROM source_events').fetchone())
        self.units = evidence_units([event])
        ref = self.units[0]['ref']
        for key in ('packet','duplicate','context'):
            delta = {'key':key,'origin_ref':ref,'title':key,'owner':None,'owner_confidence':'unknown',
                'status':'unknown','next_check':'Inspect evidence','evidence_refs':[ref],'state_ref':ref,
                'closure_evidence':[],'supersedes':None,'reopen':False}
            apply_followups(self.db,'work','original-'+key,[delta],self.units,1)
        self.candidates = self.runtime.memory_page('work','followups')['records']
        self.keys = {row['key']:row['source_key'] for row in self.candidates}

    def review(self,key,label='candidate',canonical=None):
        return {'source_key':self.keys[key],'revision':1,'classification':label,
            'duplicate_of':self.keys[canonical] if canonical else None,
            'evidence_refs':[self.units[0]['ref']],'reason':'Original evidence establishes this concern.'}

    def test_review_does_not_close_or_erase_and_new_revision_reappears(self):
        revision = self.runtime.memory_page('work','followups')['registry_revision']
        before = [tuple(row) for row in self.db.execute('SELECT * FROM followups')]
        apply(self.db,'work','review',[self.review('duplicate','duplicate','packet'),
            self.review('context','context_only')],self.candidates,self.units,2)
        self.assertEqual(before,[tuple(row) for row in self.db.execute('SELECT * FROM followups')])
        self.assertEqual(self.runtime.memory_page('work','followups',current_only=True)['total_matching'],1)
        self.assertEqual(self.runtime.memory_page('work','followups')['total_matching'],3)
        self.assertEqual(counts(self.db,'work')['excluded_from_shortlist'],2)
        self.assertEqual(self.runtime.memory_page('work','followups')['registry_revision'], revision+2)
        self.assertEqual(self.runtime.context('work')['followup_registry']['registry_revision'], revision+2)
        self.assertEqual(self.runtime.memory_page('work','followup_classifications')['total_matching'],2)
        self.db.execute('UPDATE followups SET revision=2 WHERE source_key=?',(self.keys['context'],))
        self.assertEqual(self.runtime.memory_page('work','followups',current_only=True)['total_matching'],2)
        row=next(row for row in self.runtime.memory_page('work','followups')['records'] if row['key']=='context')
        self.assertFalse(row['candidate_review']['effective'])

    def test_revision_foreign_evidence_cycles_and_hidden_canonical_rejected(self):
        for reviews in ([dict(self.review('context'),revision=2)],
                        [dict(self.review('context'),evidence_refs=['foreign'])],
                        [self.review('packet','duplicate','duplicate'),self.review('duplicate','duplicate','packet')]):
            with self.assertRaises(ValueError):
                apply(self.db,'work','invalid',reviews,self.candidates,self.units,2)
        apply(self.db,'work','good',[self.review('duplicate','duplicate','packet')],self.candidates,self.units,2)
        with self.assertRaises(ValueError):
            apply(self.db,'work','hide-canonical',[self.review('packet','context_only')],self.candidates,self.units,3)
        self.assertEqual(counts(self.db,'work')['reviewed_current_revision'],1)

    def test_prepare_uses_originals_and_raw_pagination_keeps_labels(self):
        batch=prepare(self.db,'work',[row['record_id'] for row in self.candidates])
        self.assertEqual(batch['units'][0]['text'],'Please review the received packet')
        self.assertEqual(batch['coverage']['missing_original_refs'],[])
        apply(self.db,'work','review',[self.review('context','context_only')],self.candidates,self.units,2)
        seen=[];before=None
        while True:
            page=self.runtime.memory_page('work','followups',limit=1,before=before)
            seen.extend(page['records']);before=page['next_before']
            if before is None:break
        self.assertEqual(len(seen),3)
        self.assertEqual(next(row for row in seen if row['key']=='context')['candidate_review']['classification'],'context_only')
        self.assertEqual(self.runtime.context('work')['followup_registry']['candidate_review']['excluded_from_shortlist'],1)

    def test_cli_saves_model_review_then_applies_without_requerying_provider(self):
        from team_runtime.review_followups import main
        from team_runtime.models import RoleResult
        batch_file = Path(self.runtime.connection.execute('PRAGMA database_list').fetchone()[2]).parent/'batch.json'
        database = self.runtime.connection.execute('PRAGMA database_list').fetchone()[2]
        self.db.commit()
        args = ['review', '--db', database, '--scope', 'work', '--batch-file', str(batch_file)]
        for row in self.candidates:
            args += ['--record-id', str(row['record_id'])]
        result = RoleResult('reviewed', followup_classifications=[self.review('context','context_only')])
        with patch('team_runtime.review_followups.CodexProvider') as provider, patch('sys.stdout',io.StringIO()):
            provider.return_value.run.return_value = result
            with patch('sys.argv',args):main()
            self.assertEqual(counts(self.db,'work')['reviewed_current_revision'],0)
            self.assertEqual(batch_file.stat().st_mode & 0o777,0o600)
            with patch('sys.argv',args+['--apply']), self.assertRaisesRegex(RuntimeError,'active runtime'):main()
            self.runtime.close()
            with patch('sys.argv',args+['--apply']):main()
            provider.return_value.run.assert_called_once()
        with sqlite3.connect(database) as db:
            db.row_factory=sqlite3.Row
            self.assertEqual(counts(db,'work')['reviewed_current_revision'],1)
        self.assertEqual(json.loads(batch_file.read_text())['coverage']['unreviewed_candidates'],2)
