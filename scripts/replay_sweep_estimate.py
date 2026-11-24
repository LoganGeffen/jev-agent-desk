from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
import time
from collections import Counter
from pathlib import Path

from team_runtime.models import RoleResult, SourceEvent
from team_runtime.runtime import TeamRuntime
from team_runtime.sweep import SweepScheduler
from team_runtime.sweep_filter import filter_events


class CountingProvider:
    def __init__(self):
        self.calls = 0

    def run_sweep(self, awareness, task_coordination):
        self.calls += 1
        return {
            'awareness': RoleResult('replay', followup_reviewed_refs=tuple(
                unit['ref'] for unit in awareness.followup_evidence
            )),
            'task_coordination': RoleResult('replay'),
        }


def load_events(path: Path):
    connection = sqlite3.connect(f'file:{path.resolve()}?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    maximum = connection.execute('SELECT max(accepted_at) FROM source_events').fetchone()[0]
    rows = connection.execute(
        '''SELECT event_id,source_id,item_id,revision,payload,evidence_ref,accepted_at
           FROM source_events WHERE accepted_at>? ORDER BY accepted_at,event_id''',
        (maximum - 86400,),
    ).fetchall()
    copied = [dict(row) | {'payload': json.loads(row['payload'])} for row in rows]
    connection.close()
    return maximum - 86400, maximum, copied


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('db', type=Path)
    args = parser.parse_args()
    start, end, events = load_events(args.db)
    totals, filtered = Counter(), Counter()
    for bucket_start in range(0, 86400, 1800):
        bucket = [event for event in events if start + bucket_start < event['accepted_at'] <= start + bucket_start + 1800]
        totals.update(event['source_id'] for event in bucket)
        result = filter_events(bucket, ('logan@cannamatrix.com',))
        filtered.update(event['source_id'] for event in result.filtered)
    with tempfile.TemporaryDirectory() as folder:
        runtime = TeamRuntime(Path(folder) / 'replay.sqlite3', pull_forward=False)
        provider = CountingProvider()
        scheduler = SweepScheduler(
            runtime, provider, scope='work', interval_seconds=1800,
            max_events=64, max_bytes=196608, self_emails=('logan@cannamatrix.com',),
        )
        base = time.time()
        cursors = {}
        for index in range(48):
            upper = start + (index + 1) * 1800
            bucket = [event for event in events if upper - 1800 < event['accepted_at'] <= upper]
            by_source = {}
            for event in bucket:
                by_source.setdefault(event['source_id'], []).append(SourceEvent(
                    event['event_id'], event['item_id'], event['revision'], event['payload'], event['evidence_ref']
                ))
            for source_id, source_events in by_source.items():
                previous = cursors.get(source_id)
                cursor = str(int(previous or 0) + 1)
                runtime.accept_batch('work', source_id, previous, cursor, source_events)
                cursors[source_id] = cursor
            scheduler.run_due(base + (index + 1) * 1800)
        scheduler.close()
        runtime.close()
    print(json.dumps({
        'window': {'start': start, 'end': end, 'seconds': 86400},
        'events': len(events),
        'calls_per_day': provider.calls,
        'filtered_share_by_source': {
            source: {'filtered': filtered[source], 'total': total,
                     'share': round(filtered[source] / total, 4)}
            for source, total in sorted(totals.items())
        },
    }, sort_keys=True))


if __name__ == '__main__':
    main()
