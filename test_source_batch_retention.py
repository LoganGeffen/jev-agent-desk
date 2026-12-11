from dataclasses import asdict
from pathlib import Path
import tempfile
import time
import unittest

from team_runtime import TeamRuntime, SourceEvent
from team_runtime.models import IntakeConflict
from team_runtime.runtime import BATCH_PRUNE_PER_ACCEPT, BATCH_RETENTION_SECONDS, _json


class SourceBatchRetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.runtime = TeamRuntime(Path(self.temp.name)/'test.sqlite'); self.addCleanup(self.runtime.close)
        self.db = self.runtime.connection

    def event(self, n, text='x'):
        return SourceEvent(f'e{n}', f'i{n}', 1, {'text': text * 5000}, f'ref:{n}')

    def test_signature_is_a_short_hash_and_replay_still_checked(self):
        self.runtime.accept_batch('work', 'mail', None, '1', [self.event(1)])
        (signature,) = self.db.execute('SELECT signature FROM source_batches').fetchone()
        self.assertTrue(signature.startswith('sha256:'))
        self.assertLess(len(signature), 80)
        self.assertEqual(self.runtime.accept_batch('work', 'mail', None, '1', [self.event(1)]), 0)
        with self.assertRaises(IntakeConflict):
            self.runtime.accept_batch('work', 'mail', None, '1', [self.event(1, 'y')])

    def test_legacy_full_json_signature_still_matches_replay(self):
        self.runtime.accept_batch('work', 'mail', None, '1', [self.event(1)])
        legacy = _json([asdict(self.event(1))])
        self.db.execute('UPDATE source_batches SET signature=?', (legacy,)); self.db.commit()
        self.assertEqual(self.runtime.accept_batch('work', 'mail', None, '1', [self.event(1)]), 0)

    def test_old_batches_are_pruned_across_sources_a_few_at_a_time(self):
        for n in range(25):
            self.runtime.accept_batch('work', f'retired{n}', None, '1', [self.event(n)])
        self.runtime.accept_batch('work', 'chat', None, '1', [self.event(99)])
        self.db.execute('UPDATE source_batches SET accepted_at=? WHERE source_id!=?',
                        (time.time() - BATCH_RETENTION_SECONDS - 60, 'chat'))
        self.db.commit()
        count = lambda: self.db.execute('SELECT count(*) FROM source_batches').fetchone()[0]
        self.runtime.accept_batch('work', 'mail', None, '1', [self.event(100)])
        self.assertEqual(count(), 25 - BATCH_PRUNE_PER_ACCEPT + 2)
        self.runtime.accept_batch('work', 'mail', '1', '2', [self.event(101)])
        rows = self.db.execute('SELECT source_id, cursor FROM source_batches ORDER BY rowid').fetchall()
        self.assertEqual([tuple(r) for r in rows], [('chat', '1'), ('mail', '1'), ('mail', '2')])

if __name__ == '__main__':
    unittest.main()
