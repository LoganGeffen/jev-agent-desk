from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from team_runtime.brain import Brain
from team_runtime.compact_context import block
from team_runtime.sweep import _leaf_text
from team_runtime.sweep_filter import filter_events


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('db', type=Path)
    parser.add_argument('--scope', default='work')
    parser.add_argument('--brain', type=Path)
    parser.add_argument('--max-events', type=int, default=64)
    parser.add_argument('--max-bytes', type=int, default=196608)
    args = parser.parse_args()
    db = sqlite3.connect(f'file:{args.db.resolve()}?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    maximum = db.execute('SELECT max(accepted_at) FROM source_events').fetchone()[0]
    rows = db.execute('SELECT * FROM source_events WHERE accepted_at>? ORDER BY accepted_at,event_id',
                      (maximum - 86400,)).fetchall()
    events = [dict(row) | {'payload': json.loads(row['payload'])} for row in rows]
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    loops = [dict(row) for row in db.execute("SELECT * FROM loops WHERE scope=? AND status='open'", (args.scope,))] if 'loops' in tables else []
    rules = [dict(row) for row in db.execute('SELECT * FROM user_rules WHERE scope IN (?,?) AND active=1', (args.scope, '*'))] if 'user_rules' in tables else []
    db.close()
    brain = Brain(args.brain, read_only=True) if args.brain else None
    estimates = []
    for bucket in range(48):
        start = maximum - 86400 + bucket * 1800
        filtered = filter_events([event for event in events if start < event['accepted_at'] <= start + 1800], ('logan@cannamatrix.com',))
        selected, used = [], 0
        for event in filtered.kept:
            cost = len(json.dumps(event['payload'], ensure_ascii=False).encode()) + 512
            if len(selected) >= args.max_events or selected and used + cost > args.max_bytes:
                continue
            selected.append(event); used += cost
        if not selected:
            continue
        snippets = {}
        for event in selected:
            query = ' '.join(_leaf_text(event['payload']))[:500]
            if brain and query:
                snippets[event['evidence_ref']] = brain.search(query, args.scope, limit=3)
        payload = {'scope': args.scope, 'now': start + 1800, 'timezone': 'America/New_York',
                   'open_loops': {'loops': loops[:60], 'omitted': max(0, len(loops) - 60)},
                   'new_items': [{'event_id': row['event_id'], 'source_id': row['source_id'],
                                  'evidence_ref': row['evidence_ref'], 'accepted_at': row['accepted_at'],
                                  'payload': row['payload']} for row in selected],
                   'brain_snippets': snippets, 'user_rules': rules, 'prompt_token_budget': 25000}
        estimates.append((len(json.dumps(payload, ensure_ascii=False).encode()) + 3) // 4)
    sessions = brain.sessions(24) if brain else []
    if brain:
        brain.close()
    context = block({args.scope: loops}, sessions)
    print(json.dumps({'sweeps': len(estimates), 'prompt_tokens': {
        'median': round(statistics.median(estimates), 1) if estimates else 0,
        'max': max(estimates, default=0)}, 'injected_context': {
        'bytes': len(context.encode()), 'estimated_tokens': (len(context.encode()) + 3) // 4}}, sort_keys=True))


if __name__ == '__main__':
    main()
