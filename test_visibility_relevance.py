import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from team_runtime import TeamRuntime, SourceEvent
from team_runtime.native_provider import CodexProvider
from team_runtime.scheduler import TeamScheduler


@unittest.skipUnless(os.environ.get('RUN_VISIBILITY_MODEL_REPLAY'), 'explicit authorized provider replay')
class VisibilityRelevanceReplay(unittest.TestCase):
    def test_original_evidence_retains_materials_without_inventing_review_work(self):
        output = Path(os.environ['RUN_VISIBILITY_MODEL_REPLAY'])
        output.mkdir(parents=True, exist_ok=True)
        popen = subprocess.Popen
        wave = 0

        class Capture:
            def __init__(self, command, **kwargs):
                self.output = Path(command[command.index('--output-last-message') + 1])
                self.errors = kwargs['stderr']
                self.process = popen(command, **kwargs)
                (output / f'{wave}-command.json').write_text(json.dumps(command))

            def __getattr__(self, name):
                return getattr(self.process, name)

            def communicate(self, data, timeout):
                (output / f'{wave}-prompt.txt').write_bytes(data)
                result = self.process.communicate(data, timeout=timeout)
                if self.output.exists():
                    (output / f'{wave}-response.json').write_bytes(self.output.read_bytes())
                self.errors.seek(0)
                headers = [line for line in self.errors.read().decode(errors='replace').splitlines()
                           if line.startswith(('model:', 'provider:', 'reasoning effort:', 'sandbox:'))]
                (output / f'{wave}-model.txt').write_text('\n'.join(headers))
                return result

        texts = [
            ('microtask', 'native-thread:map', '2026-10-05T10:00:00Z', 'Historical conversation: User: remove the auxiliary text beneath the map. Assistant: Removed it; the map now only shows controls. User: Thanks, that looks right.', 'user'),
            ('answer', 'native-thread:question', '2026-10-06T10:00:00Z', 'User: Which folder contains the map? Assistant: /projects/map.', 'assistant'),
            ('claim', 'native-thread:repair', '2026-10-07T10:00:00Z', 'Assistant: Fixed the dropdown navigation and separate zoom controls; tests pass.', 'assistant'),
            ('receipt', 'gmail:thread:receipt', '2026-11-12T10:00:00Z', 'Automated delivery receipt: your message was delivered successfully.', 'external_evidence'),
            ('packet', 'gmail:thread:assay', '2026-11-12T11:00:00Z', 'Oren: Here are the assay slides and SOP we discussed. Please look at the annotations before our next discussion. Attachment names supplied; contents unavailable.', 'external_evidence'),
            ('reply', 'gmail:thread:extraction', '2026-11-12T12:00:00Z', 'Elin: In response to your extraction-method question, use a bead mill for these tissue types, but pilot lysis time before the final protocol. The protocol PDF is attached; its contents are not supplied.', 'external_evidence'),
            ('draft', 'gmail:thread:quote', '2026-11-12T13:00:00Z', 'Gmail labels: DRAFT. To vendor: Could you send a quote for the bench mill? No sent receipt exists.', 'external_evidence'),
            ('meeting', 'slack:lab:meeting', '2026-11-12T14:00:00Z', 'Kyla: We agreed Logan will bring the variant annotation report to our meeting next week.', 'external_evidence'),
        ]
        with tempfile.TemporaryDirectory() as temporary:
            runtime = TeamRuntime(Path(temporary) / 'team.sqlite')
            runtime.ensure_responsibility('awareness', 'work', 'awareness', 300, 0)
            scheduler = TeamScheduler(runtime, CodexProvider(timeout=180), max_workers=1)
            try:
                for wave in (1, 2):
                    events = [SourceEvent(f'{wave}:{key}', f'{wave}:{key}', 1,
                                          {'text': text + ('\nOriginal message copied into another source snapshot.' if wave == 2 else ''), 'timestamp': date, 'thread_ref': origin, 'role': role},
                                          f'fiction:{key}') for key, origin, date, text, role in texts]
                    runtime.accept_batch('work', f'fixture-{wave}', None, '1', events)
                    with patch('team_runtime.native_provider.subprocess.Popen', Capture):
                        outcomes = scheduler.run_due(now=2000000000 + wave * 1000)
                    rows = runtime.memory_page('work', 'followups', limit=20)['records']
                    (output / f'{wave}-state.json').write_text(json.dumps({'outcomes': outcomes, 'rows': rows}, indent=2))
                    origins = [row['origin_ref'] for row in rows]
                    reviewed = runtime.connection.execute('SELECT count(*) FROM followup_unit_reviews').fetchone()[0]
                    self.assertEqual(reviewed, wave * len(texts))
                    self.assertCountEqual(origins, ['gmail:thread:assay', 'gmail:thread:extraction', 'gmail:thread:quote', 'slack:lab:meeting'])
                    self.assertTrue(all(row['status'] != 'closed' for row in rows))
                    if wave == 1:
                        keys = {row['source_key'] for row in rows}
                    else:
                        self.assertEqual(keys, {row['source_key'] for row in rows})
            finally:
                scheduler.close()
                runtime.close()


if __name__ == '__main__':
    unittest.main()
