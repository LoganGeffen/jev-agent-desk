from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from .followups import evidence_units
from .followup_classification import apply, validate
from .models import RoleContext
from .native_provider import CodexProvider
from .rollover import atomic_json
from .runtime import TeamRuntime


def prepare(db, scope, record_ids):
    if not 1 <= len(set(record_ids)) <= 24:
        raise ValueError('review batch requires 1–24 distinct candidate record IDs')
    candidates, sources, missing = [], {}, []
    for record_id in dict.fromkeys(record_ids):
        row = db.execute('SELECT rowid AS record_id,* FROM followups WHERE scope=? AND rowid=?', (scope, record_id)).fetchone()
        if row is None:
            raise ValueError('candidate record not found in scope')
        candidate = dict(row)
        candidate['key'] = candidate['source_key'][len(candidate['origin_ref'])+1:]
        for field in ('evidence_refs','closure_evidence','source_record_refs'):
            candidate[field] = json.loads(candidate[field])
        candidates.append(candidate)
        for ref in candidate['source_record_refs']:
            if ref in sources:
                continue
            if isinstance(ref, str) and ref.startswith('source_events:') and ref.split(':')[-1].isdigit():
                event = db.execute('SELECT rowid AS record_id,* FROM source_events WHERE scope=? AND rowid=?', (scope, int(ref.split(':')[-1]))).fetchone()
            else:
                event = db.execute('SELECT rowid AS record_id,* FROM source_events WHERE scope=? AND evidence_ref=? LIMIT 1', (scope, ref)).fetchone()
            if event:
                sources[ref] = dict(event)
            else:
                missing.append(ref)
    requested = {ref for row in candidates for ref in row['evidence_refs']}
    units = [unit for unit in evidence_units(sources.values()) if unit['ref'] in requested]
    if len(json.dumps(units).encode()) > 48*1024:
        raise ValueError('batch original evidence exceeds 48KB; select fewer candidates')
    return {'scope':scope,'batch_id':'candidate-review-'+uuid.uuid4().hex,'candidates':candidates,'units':units,
        'coverage':{'selected_candidates':len(candidates),'supplied_units':len(units),
            'missing_source_records':missing,'missing_original_refs':sorted(requested-{u['ref'] for u in units}),
            'upstream_omitted_units':sum(bool(u['content_omitted']) for u in units)}}


def main():
    parser = argparse.ArgumentParser(description='Bounded original-evidence candidate review; no task execution or closure.')
    parser.add_argument('--db',type=Path,required=True)
    parser.add_argument('--scope',required=True)
    parser.add_argument('--record-id',type=int,action='append',default=[])
    parser.add_argument('--batch-file',type=Path,required=True)
    parser.add_argument('--model')
    parser.add_argument('--apply',action='store_true')
    args = parser.parse_args()
    if args.batch_file.is_symlink():
        raise ValueError('batch file cannot be a symlink')
    if args.batch_file.exists():
        if args.batch_file.stat().st_mode & 0o077:
            raise PermissionError('batch file must be owner-only')
        batch = json.loads(args.batch_file.read_text())
        if batch['scope'] != args.scope or batch['database'] != str(args.db.resolve()):
            raise ValueError('batch scope/database mismatch')
    else:
        with sqlite3.connect('file:'+str(args.db.resolve())+'?mode=ro',uri=True) as db:
            db.row_factory = sqlite3.Row
            batch = prepare(db,args.scope,args.record_id)
        batch.update(database=str(args.db.resolve()),requested_model=args.model)
        args.batch_file.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        with os.fdopen(os.open(args.batch_file,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),'w') as stream:
            json.dump(batch,stream)
    if 'reviews' not in batch:
        context = RoleContext(batch['batch_id'],args.scope,'awareness',0,(),(),(),(),(),(),
            context_window={'classification_reconciliation_only':True},
            followups=batch['candidates'],followup_evidence=batch['units'])
        provider = CodexProvider(model=batch['requested_model'])
        started = time.monotonic()
        result = provider.run('awareness',context)
        metadata = getattr(provider, 'last_run_metadata', None)
        if isinstance(metadata, dict):
            batch['provider_run'] = dict(metadata, seconds=time.monotonic()-started)
        batch['reviews'] = list(result.followup_classifications)
        validate(batch['reviews'],batch['candidates'],batch['units'])
        batch['coverage']['reviewed_candidates'] = len(batch['reviews'])
        batch['coverage']['unreviewed_candidates'] = len(batch['candidates'])-len(batch['reviews'])
        atomic_json(args.batch_file,batch)
    if args.apply:
        runtime = TeamRuntime(args.db)
        try:
            with runtime._transaction() as db:
                apply(db,args.scope,batch['batch_id'],batch['reviews'],batch['candidates'],batch['units'],time.time())
        finally:
            runtime.close()
    print(json.dumps({'batch_file':str(args.batch_file),'applied':args.apply,'coverage':batch['coverage']}))


if __name__ == '__main__':
    main()
