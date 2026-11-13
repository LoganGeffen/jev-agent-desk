import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from team_runtime.followup_replay import stage_archive
from team_runtime.backfill import BackfillSource


class ArchiveReplayTests(unittest.TestCase):
    def test_original_identity_dates_coverage_and_live_cursor_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); db = root / 'source.db'; ledger = root / 'replay.db'
            with closing(sqlite3.connect(db)) as c, c:
                c.execute('CREATE TABLE source_events(scope TEXT, source_id TEXT, payload TEXT, evidence_ref TEXT, accepted_at REAL)')
                c.execute('CREATE TABLE source_cursors(scope TEXT,source_id TEXT,cursor TEXT)')
                c.execute("INSERT INTO source_cursors VALUES ('work','mail','untouched')")
                def insert(ref, date, text, accepted=150):
                    payload = {'followup_evidence': [{'ref': ref, 'origin_ref': 'mail:thread', 'source_at': date, 'text': text}]}
                    c.execute('INSERT INTO source_events VALUES (?,?,?,?,?)', ('work','mail',json.dumps(payload),'original:'+ref,accepted))
                insert('mail:1',120,'short')
                insert('mail:1',120,'fuller original message')
                insert('mail:old',80,'outside requested interval')
                insert('mail:unknown',None,'undated original, uncertainty retained')
            coverage = stage_archive(db,ledger,scope='work',start=100,end=200)
            self.assertEqual(coverage['unique_original_units'],2)
            self.assertEqual(coverage['undated_units'],1)
            self.assertEqual(coverage['omitted_source_records'],0)
            source = BackfillSource('archive','work',ledger)
            batch = source.poll(None)
            self.assertIn('backfill_coverage', batch.events[0].payload)
            units = next(event.payload['followup_evidence'] for event in batch.events if 'followup_evidence' in event.payload)
            self.assertEqual(units[0]['text'],'fuller original message')
            self.assertEqual(units[0]['source_record_ref'],'source_events:2')
            self.assertIsNone(units[1]['source_at'])
            self.assertIsNone(source.poll(batch.cursor))
            with closing(sqlite3.connect(db)) as c, c:
                self.assertEqual(c.execute('SELECT cursor FROM source_cursors').fetchone()[0],'untouched')
            with self.assertRaises(ValueError):
                stage_archive(db,ledger,scope='work',start=100,end=200)

    def test_bounded_scan_exposes_omissions(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);db=root/'source.db'
            with closing(sqlite3.connect(db)) as c, c:
                c.execute('CREATE TABLE source_events(scope TEXT,source_id TEXT,payload TEXT,evidence_ref TEXT,accepted_at REAL)')
                for i in range(3):
                    c.execute('INSERT INTO source_events VALUES (?,?,?,?,?)',('work','synthetic',json.dumps({'text':str(i),'timestamp':150}),'message:'+str(i),150))
            result=stage_archive(db,root/'ledger.db',scope='work',start=100,end=200,max_records=1)
            self.assertEqual(result['scanned_records'],1)
            self.assertEqual(result['omitted_source_records'],2)


if __name__ == '__main__':
    unittest.main()
