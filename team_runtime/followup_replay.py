"""Stage retained originals for reconciliation without resetting source consumption."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3

from .backfill import BackfillLedger, digest, timestamp
from .followups import evidence_units
from .models import SourceEvent


def stage_archive(database, ledger_path, *, scope, start, end, max_records=20000):
    if not 0 < start < end or not 1 <= max_records <= 50000:
        raise ValueError('Invalid replay bounds')
    source = sqlite3.connect(f'file:{Path(database).resolve()}?mode=ro', uri=True)
    source.row_factory = sqlite3.Row
    spec = {'scope': scope, 'start': start, 'end': end, 'tasks': [],
            'mode': 'retained_original_replay', 'database': str(Path(database).resolve())}
    ledger = BackfillLedger(ledger_path, spec)
    try:
        if ledger.db.execute('SELECT count(*) FROM tasks').fetchone()[0]:
            raise ValueError('Replay already staged; consume existing ledger rather than duplicate')
        upper = source.execute('SELECT max(rowid) FROM source_events WHERE scope=?', (scope,)).fetchone()[0] or 0
        units, by_source = {}, {}
        scanned = undated = omitted = 0
        rows = source.execute('''SELECT rowid AS record_id,* FROM source_events
            WHERE scope=? AND rowid<=? AND accepted_at>=? AND accepted_at<=?
            ORDER BY rowid LIMIT ?''', (scope, upper, start, end, max_records + 1))
        for row in rows:
            if scanned == max_records:
                omitted = source.execute('''SELECT count(*) FROM source_events
                    WHERE scope=? AND rowid>? AND rowid<=? AND accepted_at>=? AND accepted_at<=?''',
                    (scope, row['record_id'] - 1, upper, start, end)).fetchone()[0]
                break
            scanned += 1
            original = dict(row)
            batch = evidence_units([original])
            by_source[row['source_id']] = by_source.get(row['source_id'], 0) + 1
            for unit in batch:
                dated = unit.get('source_at')
                if dated is not None and not start <= dated <= end:
                    continue
                if dated is None:
                    unit['date_basis'] = 'unknown; collected_in_window_does_not_establish_request_date'
                unit['source_record_ref'] = 'source_events:' + str(row['record_id'])
                old = units.get(unit['ref'])
                document = unit['ref'].startswith('drive:file:')
                if old is None or document or len(unit['text']) > len(old['text']):
                    units[unit['ref']] = unit
        ordered = sorted(units.values(), key=lambda x: (x.get('source_at') is None, -(x.get('source_at') or 0), x['ref']))
        undated = sum(u.get('source_at') is None for u in ordered)
        coverage = {'start': start, 'end': end, 'snapshot_max_record_id': upper,
                    'scanned_records': scanned, 'source_records': by_source,
                    'unique_original_units': len(ordered), 'undated_units': undated,
                    'omitted_source_records': omitted,
                    'semantics': 'Retained originals only; not provider coverage. Undated records use collection bounds only. Newest dated evidence first; latest retained document and fullest message per stable source identity. Content truncation remains explicit. External backfill and current draft inventory are separate.'}
        groups, group, size = [], [], 0
        for unit in ordered:
            length = len(json.dumps(unit).encode())
            if group and (len(group) >= 4 or size + length > 12000):
                groups.append(group); group, size = [], 0
            group.append(unit); size += length
        if group:
            groups.append(group)
        with ledger.db:
            for index, group in enumerate(groups):
                payload = {'kind': 'followup_original_replay', 'authority': 'source_evidence',
                           'followup_evidence': group, 'backfill_coverage': coverage}
                identity = digest([ledger.job_id, index, payload])
                event = SourceEvent(identity, identity, 1, payload, 'reconciliation:' + ledger.job_id + ':' + str(index))
                ledger.db.execute('INSERT INTO spool(event) VALUES (?)', (json.dumps(asdict(event)),))
            ledger.db.execute('INSERT INTO tasks VALUES (?,?,NULL,?,1,NULL,?)',
                              ('retained-originals', '{}', 'complete' if not omitted else 'partial', json.dumps(coverage)))
        return dict(coverage, batches=len(groups), job_id=ledger.job_id)
    finally:
        source.close()
        ledger.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--ledger', type=Path, required=True)
    parser.add_argument('--scope', required=True)
    parser.add_argument('--start', required=True)
    parser.add_argument('--end', required=True)
    parser.add_argument('--max-records', type=int, default=20000)
    args = parser.parse_args()
    print(json.dumps(stage_archive(args.database, args.ledger, scope=args.scope,
                                  start=timestamp(args.start), end=timestamp(args.end),
                                  max_records=args.max_records), indent=2))


if __name__ == '__main__':
    main()
