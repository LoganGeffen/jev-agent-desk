from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import hashlib
import re


STATES = ('open', 'waiting', 'unknown', 'closed')
FIELDS = {'key', 'origin_ref', 'title', 'owner', 'owner_confidence', 'status', 'next_check', 'evidence_refs', 'closure_evidence', 'supersedes', 'reopen', 'state_ref'}


def timestamp(value):
    try:
        if isinstance(value, (int, float)) or isinstance(value, str) and re.fullmatch(r'\d+(?:\.\d+)?', value):
            value = float(value)
            return value / 1000 if value > 10**12 else value
        try:
            result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        except ValueError:
            result = parsedate_to_datetime(str(value))
        return result.replace(tzinfo=result.tzinfo or timezone.utc).timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def evidence_units(events):
    units = {}
    for event in events:
        payload = event.get('payload', {})
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            continue
        record_ref = 'source_events:' + str(event['record_id']) if event.get('record_id') else event.get('evidence_ref')
        def add(ref, origin, date, text, basis='original_message_time', omitted=False):
            if not isinstance(ref, str) or not isinstance(origin, str) or not isinstance(text, str) or not text:
                return
            unit = {'ref': ref, 'origin_ref': origin, 'source_at': timestamp(date), 'date_basis': basis,
                    'source_record_ref': record_ref, 'source_role': payload.get('role', 'external_evidence'),
                    'closure_eligible': payload.get('role') != 'assistant' and not text.lstrip().startswith('<realtime_delegation>'), 'text': text[:12000], 'content_omitted': bool(omitted) or len(text) > 12000}
            old = units.get(ref)
            if old is None or len(unit['text']) > len(old['text']):
                units[ref] = unit
        for unit in payload.get('followup_evidence', []):
            if isinstance(unit, dict):
                add(unit.get('ref'), unit.get('origin_ref'), unit.get('source_at'), unit.get('text'), unit.get('date_basis', 'original_provider_time'), unit.get('content_omitted', False) or unit.get('truncated', False))
                if unit.get('ref') in units:
                    for key in ('source_record_ref', 'source_role', 'closure_eligible'):
                        if key in unit:
                            units[unit['ref']][key] = unit[key]
        heads = {m['id']: m for m in payload.get('messages', []) if isinstance(m, dict) and isinstance(m.get('id'), str)} if isinstance(payload.get('messages'), list) else {}
        for thread in payload.get('threads', []):
            if not isinstance(thread, dict):
                continue
            for message in thread.get('messages', []):
                if not isinstance(message, dict) or not message.get('id'):
                    continue
                head = heads.get(message['id'], {})
                headers = message.get('headers', {})
                add('gmail:message:'+message['id'], 'gmail:thread:'+str(thread['id']),
                    message.get('email_ts') or head.get('email_ts') or headers.get('date'), json.dumps({'headers': headers, 'labels': message.get('labels', head.get('labels', head.get('label_ids', [])))}, ensure_ascii=False)+'\n'+message.get('text', ''), omitted=message.get('truncated') or message.get('sensitive_content_omitted'))
        for message in heads.values():
            ref = 'gmail:message:'+message['id']
            if ref not in units:
                add(ref, 'gmail:thread:'+str(message.get('thread_id', message['id'])), message.get('email_ts'), json.dumps(message, ensure_ascii=False))
        texts = [(payload.get('messages', {}), None)] + [(thread.get('text', thread.get('content', {})), thread) for thread in payload.get('threads', []) if isinstance(thread, dict)]
        for raw, parent in texts:
            omitted = raw.get('truncated', False) if isinstance(raw, dict) else False
            raw = raw.get('text', '') if isinstance(raw, dict) else raw if isinstance(raw, str) else ''
            if not raw:
                continue
            from .connected_content import slack_blocks
            for key, text in slack_blocks(raw):
                if not isinstance(key, tuple):
                    if 'Message' in text or text.startswith('Context '):
                        ref = 'slack-context:' + str(key)
                        add(ref, ref, None, text, 'unattributed_slack_context', omitted=omitted)
                        if ref in units:
                            units[ref]['closure_eligible'] = False
                    continue
                channel, ts = key
                channel = channel or (parent.get('channel_id') if parent else None)
                if not channel:
                    continue
                thread = re.search(r'Thread(?: TS|_ts| timestamp):\s*(\d+\.\d+)', text)
                origin_ts = parent.get('thread_ts') if parent else None
                add(f'slack:{channel}:{ts}', f'slack:{channel}:{origin_ts or (thread[1] if thread else ts)}', ts, text, omitted=omitted or bool(parent and parent.get('truncated')))
        files = {file['id']: file for file in payload.get('files', []) if isinstance(file, dict) and file.get('id')}
        for document in payload.get('documents', []):
            if not isinstance(document, dict) or not document.get('id'):
                continue
            content = document.get('content', document.get('text', ''))
            content = content.get('text', '') if isinstance(content, dict) else content
            if isinstance(content, str) and content:
                ref = 'drive:file:' + document['id']
                if document.get('content_offset') or document.get('truncated') and 'content_offset' in document:
                    ref += '#sha256=' + document['content_sha256'] + ':offset=' + str(document['content_offset'])
                add(ref, 'drive:file:'+document['id'],
                    document.get('updated_at') or document.get('modifiedTime') or document.get('modified_time') or files.get(document['id'], {}).get('modifiedTime'), content, 'document_modified_time_not_request_date', document.get('truncated', False))
        if isinstance(payload.get('text'), str):
            ref = event.get('evidence_ref')
            add(ref, payload.get('thread_ref') or payload.get('session_id') or ref,
                payload.get('source_at') or payload.get('timestamp') or payload.get('created_at'), payload['text'], omitted=payload.get('text_truncated') or payload.get('truncated'))
    return list(units.values())


def create_schema(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS followups (
            source_key TEXT NOT NULL, scope TEXT NOT NULL, origin_ref TEXT NOT NULL,
            title TEXT NOT NULL, owner TEXT, owner_confidence TEXT NOT NULL, status TEXT NOT NULL,
            next_check TEXT, evidence_refs TEXT NOT NULL, closure_evidence TEXT NOT NULL,
            source_record_refs TEXT NOT NULL, source_at REAL, first_source_at REAL,
            superseded_by TEXT, revision INTEGER NOT NULL, authority TEXT NOT NULL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY(scope,source_key));
        CREATE INDEX IF NOT EXISTS followups_origin ON followups(scope,origin_ref);
        CREATE TABLE IF NOT EXISTS followup_coverage (scope TEXT NOT NULL,job_id TEXT NOT NULL,source_id TEXT NOT NULL,payload TEXT NOT NULL,observed_at REAL NOT NULL,PRIMARY KEY(scope,job_id,source_id));
        CREATE TABLE IF NOT EXISTS followup_event_units (event_id TEXT NOT NULL,scope TEXT NOT NULL,ref TEXT NOT NULL,fingerprint TEXT NOT NULL,PRIMARY KEY(event_id,ref));
        CREATE INDEX IF NOT EXISTS followup_units_scope ON followup_event_units(scope,ref,fingerprint);
        CREATE TABLE IF NOT EXISTS followup_unit_reviews (scope TEXT NOT NULL, ref TEXT NOT NULL, fingerprint TEXT NOT NULL, task_id TEXT NOT NULL, reviewed_at REAL NOT NULL, PRIMARY KEY(scope,ref,fingerprint));
        CREATE TABLE IF NOT EXISTS followup_history (
            scope TEXT NOT NULL, source_key TEXT NOT NULL, commit_id TEXT NOT NULL,
            payload TEXT NOT NULL, outcome TEXT NOT NULL, created_at REAL NOT NULL);
    ''')


    from .followup_classification import create_schema as create_reviews
    create_reviews(db)

def validate(update, units, existing_keys=()):
    if not isinstance(update, dict) or set(update) != FIELDS:
        raise ValueError('invalid follow-up update fields')
    if not isinstance(update['key'], str) or not re.fullmatch('[a-z0-9][a-z0-9_-]{0,79}', update['key']):
        raise ValueError('invalid stable concern key')
    for name, limit in [('origin_ref', 500), ('title', 600)]:
        if not isinstance(update[name], str) or not update[name].strip() or len(update[name]) > limit:
            raise ValueError('invalid follow-up '+name)
    for name in ('owner', 'next_check', 'supersedes'):
        if update[name] is not None and (not isinstance(update[name], str) or len(update[name]) > 600):
            raise ValueError('invalid follow-up '+name)
    if update['status'] not in STATES or update['owner_confidence'] not in ('explicit', 'inferred', 'unknown') or type(update['reopen']) is not bool:
        raise ValueError('invalid follow-up state')
    refs = update['evidence_refs']; closure = update['closure_evidence']
    if not isinstance(refs, list) or not 1 <= len(refs) <= 8 or any(not isinstance(ref, str) or ref not in units for ref in refs):
        raise ValueError('follow-up requires original supplied evidence')
    if update['state_ref'] not in refs or (units[update['state_ref']]['origin_ref'] != update['origin_ref'] and update['origin_ref']+'#'+update['key'] not in existing_keys):
        raise ValueError('follow-up origin is not evidenced')
    if not isinstance(closure, list) or any(ref not in refs for ref in closure):
        raise ValueError('closure evidence must be cited original evidence')
    if any(not units[ref].get('closure_eligible', True) for ref in closure):
        raise ValueError('assistant or voice claims are not closure proof')
    if update['supersedes'] == update['origin_ref']+'#'+update['key']:
        raise ValueError('A follow-up cannot supersede itself')
    if update['status'] == 'closed' and update['state_ref'] not in closure:
        raise ValueError('closed follow-up requires closure evidence')
    return update['origin_ref']+'#'+update['key']


def apply(db, scope, commit_id, updates, units, now):
    evidence = {unit['ref']: unit for unit in units}
    for update in updates:
        existing = {row[0] for row in db.execute('SELECT source_key FROM followups WHERE scope=?', (scope,))}
        key = validate(update, evidence, existing)
        refs = update['evidence_refs']
        state_evidence = evidence[update['state_ref']]
        date = None if state_evidence.get('date_basis') == 'document_modified_time_not_request_date' else state_evidence['source_at']
        old = db.execute('SELECT * FROM followups WHERE scope=? AND source_key=?', (scope, key)).fetchone()
        outcome = 'applied'
        enrich = False
        attach_supersession = False
        if old:
            if old['superseded_by']:
                outcome = 'ignored_superseded'
            elif (date is None and old['source_at'] is None and old['status'] == 'unknown'
                  and not update['supersedes'] and not update['reopen'] and not update['closure_evidence']
                  and all(update[name] == old[name] for name in ('status', 'owner', 'owner_confidence'))
                  and set(refs) - set(json.loads(old['evidence_refs']))):
                enrich = True
                outcome = 'enriched_context'
            elif (date is not None and date == old['source_at'] and update['supersedes']
                  and update['state_ref'] in json.loads(old['evidence_refs']) and not update['reopen']
                  and all(update[name] == old[name] for name in ('status', 'owner', 'owner_confidence'))):
                attach_supersession = True
            elif (date is not None and date == old['source_at']
                  and update['state_ref'] in json.loads(old['evidence_refs'])
                  and set(refs) - set(json.loads(old['evidence_refs']))
                  and not update['supersedes'] and not update['reopen']):
                enrich = True
                outcome = ('enriched_context' if all(update[name] == old[name]
                    for name in ('status', 'owner', 'owner_confidence')) else 'ignored_equal_date_conflict')
            elif date is None or old['source_at'] is not None and date <= old['source_at']:
                outcome = ('ignored_equal_date_conflict' if date is not None and date == old['source_at'] and any(update[name] != old[name] for name in ('status', 'owner', 'owner_confidence')) else 'ignored_older_or_undated')
            elif old['status'] == 'closed' and update['status'] != 'closed' and not update['reopen']:
                outcome = 'ignored_closed_without_explicit_reopen'
        if date is None and update['status'] != 'unknown':
            update = {**update, 'status': 'unknown'}
        if outcome == 'applied':
            if update['status'] == 'closed':
                if date is None or old and old['source_at'] is not None and date <= old['source_at']:
                    outcome = 'ignored_undated_or_old_closure'
            if update['supersedes']:
                previous = db.execute('SELECT * FROM followups WHERE scope=? AND source_key=?', (scope, update['supersedes'])).fetchone()
                if (previous is None or date is None
                    or previous['source_at'] is not None and date <= previous['source_at']
                    or previous['status'] == 'closed' and update['status'] != 'closed' and not update['reopen']
                    or attach_supersession and (previous['source_at'] is None or previous['superseded_by'] or previous['status'] == 'closed')):
                    outcome = 'ignored_invalid_or_old_supersession'
        db.execute('INSERT INTO followup_history VALUES (?,?,?,?,?,?)',
            (scope, key, commit_id, json.dumps({**update, 'source_dates': {ref: {'source_at': evidence[ref]['source_at'], 'date_basis': evidence[ref]['date_basis']} for ref in refs}}), outcome, now))
        if enrich:
            descriptive = outcome == 'enriched_context'
            db.execute('''UPDATE followups SET title=?,next_check=?,evidence_refs=?,source_record_refs=?,
                          revision=revision+1,updated_at=? WHERE scope=? AND source_key=?''',
                (update['title'] if descriptive else old['title'],
                 update['next_check'] if descriptive else old['next_check'],
                 json.dumps(sorted(set(json.loads(old['evidence_refs'])) | set(refs))),
                 json.dumps(sorted(set(json.loads(old['source_record_refs'])) |
                                   {evidence[ref]['source_record_ref'] for ref in refs}, key=str)),
                 now, scope, key))
        if outcome != 'applied':
            continue
        if update['supersedes']:
            db.execute("UPDATE followups SET superseded_by=?,status='closed',closure_evidence=?,source_at=?,revision=revision+1,updated_at=? WHERE scope=? AND source_key=?",
                (key, json.dumps(refs), date, now, scope, update['supersedes']))
        if attach_supersession:
            db.execute('UPDATE followups SET revision=revision+1,updated_at=? WHERE scope=? AND source_key=?',
                (now, scope, key))
            continue
        values = (key, scope, update['origin_ref'], update['title'], update['owner'], update['owner_confidence'],
            update['status'], update['next_check'], json.dumps(refs), json.dumps(update['closure_evidence']),
            json.dumps([evidence[ref]['source_record_ref'] for ref in refs]), date,
            old['first_source_at'] if old else date, None, old['revision']+1 if old else 1, 'derived_evidence_only', old['created_at'] if old else now, now)
        db.execute('INSERT INTO followups VALUES ('+','.join('?' for _ in values)+') ON CONFLICT(scope,source_key) DO UPDATE SET '+
            ','.join(name+'=excluded.'+name for name in ('title','owner','owner_confidence','status','next_check','evidence_refs','closure_evidence','source_record_refs','source_at','revision','updated_at')), values)


def registry(db, scope):
    from .followup_classification import counts
    review_counts = counts(db, scope)
    counts = {row['status']: row['n'] for row in db.execute('SELECT status,count(*) AS n FROM followups WHERE scope=? GROUP BY status', (scope,))}
    windows = []
    for row in db.execute('SELECT rowid AS record_id,* FROM followup_coverage WHERE scope=? ORDER BY observed_at DESC LIMIT 12', (scope,)):
        value = json.loads(row['payload']) | {'source_id': row['source_id'], 'observed_at': row['observed_at'], 'record_id': row['record_id']}
        gaps = value.pop('content_gaps', None)
        if gaps:
            value['content_gaps_count'] = len(gaps) if isinstance(gaps, list) else 'reported'
        value.pop('analysis', None)
        if len(json.dumps(windows+[value])) > 2400:
            break
        windows.append(value)
    window_total = db.execute('SELECT count(*) FROM followup_coverage WHERE scope=?', (scope,)).fetchone()[0]
    pending = db.execute('SELECT count(*) FROM (SELECT DISTINCT u.ref,u.fingerprint FROM followup_event_units u WHERE u.scope=? AND NOT EXISTS (SELECT 1 FROM followup_unit_reviews r WHERE r.scope=u.scope AND r.ref=u.ref AND r.fingerprint=u.fingerprint))', (scope,)).fetchone()[0]
    reviews = db.execute('SELECT count(*) AS versions,count(DISTINCT ref) AS units,max(reviewed_at) AS latest FROM followup_unit_reviews WHERE scope=?', (scope,)).fetchone()
    return {'candidate_review': review_counts, 'registry_revision': db.execute('SELECT coalesce(sum(revision),0)+(SELECT count(*) FROM followup_classifications WHERE scope=?) FROM followups WHERE scope=?', (scope,scope)).fetchone()[0], 'coverage': {'windows': windows, 'windows_omitted': max(0,window_total-len(windows)), 'tracked_unit_versions_pending': pending, 'date_conflicts_pending': db.execute("SELECT count(*) FROM followup_history h JOIN followups f ON f.scope=h.scope AND f.source_key=h.source_key WHERE h.scope=? AND h.outcome='ignored_equal_date_conflict' AND h.created_at>=f.updated_at", (scope,)).fetchone()[0], 'reviewed_unit_versions': reviews['versions'], 'reviewed_original_units': reviews['units'], 'latest_review_at': reviews['latest'], 'coverage': 'Available supplied content only; pending counter indexes post-install admissions/replay, not untouched legacy archives. Source and extraction omissions remain gaps. Registry size is not proof the historical interval was fully reconciled.'}, 'total': sum(counts.values()), 'by_status': counts, 'authority': 'derived_evidence_only',
        'retrieve': {'tool': 'team_recall', 'collection': 'followups'},
        'semantics': 'Retained planning candidates, not execution authority or proof a worker is running. Unknown ownership remains visible. Page all records with next_before for a complete register; inspect closure and supersession evidence.'}


def related(db, scope, units, limit=64):
    origins = {unit['origin_ref'] for unit in units}
    refs = {unit['ref'] for unit in units}
    text = ' '.join(unit['text'] for unit in units).lower()
    words = set(re.findall(r'[a-z][a-z0-9]{2,}', text))
    stop = {'the','and','for','with','from','review','received','follow','request','unknown','work','packet'}
    scored = []
    for row in db.execute('SELECT * FROM followups WHERE scope=? ORDER BY updated_at DESC', (scope,)):
        terms = set(re.findall(r'[a-z][a-z0-9]{2,}', row['title'].lower())) - stop
        score = (1000 if refs & set(json.loads(row['evidence_refs'])) else
                 100 if row['origin_ref'] in origins else len(terms & words))
        if row['owner'] and len(row['owner']) > 2 and row['owner'].lower() in text:
            score += 2
        if score >= 2:
            scored.append((score, dict(row)))
    scored.sort(key=lambda entry: entry[0], reverse=True)
    rows = [row for _, row in scored[:limit]]
    for row in rows:
        row['key'] = row['source_key'][len(row['origin_ref'])+1:]
        for key in ('evidence_refs', 'closure_evidence', 'source_record_refs'):
            row[key] = json.loads(row[key])
        from .followup_classification import annotate
        annotate(db, scope, row)
    return rows, {'included': len(rows), 'total_matching': len(scored), 'omitted': len(scored)-len(rows),
        'content_omitted': len(scored)>len(rows), 'matching': 'exact original reference first, then source origin or bounded title/owner term overlap; matches are candidates, not proof of relevance'}


def fingerprint(unit):
    return hashlib.sha256(json.dumps({key: value for key, value in unit.items() if key != 'source_record_ref'}, sort_keys=True).encode()).hexdigest()


def unreviewed(db, scope, units):
    return [unit for unit in units if not db.execute('SELECT 1 FROM followup_unit_reviews WHERE scope=? AND ref=? AND fingerprint=?', (scope, unit['ref'], fingerprint(unit))).fetchone()]


def mark_reviewed(db, scope, task_id, refs, units, now):
    indexed = {unit['ref']: unit for unit in units}
    if any(ref not in indexed for ref in refs):
        raise ValueError('Reviewed follow-up evidence was not supplied')
    for ref in refs:
        db.execute('INSERT OR IGNORE INTO followup_unit_reviews VALUES (?,?,?,?,?)', (scope, ref, fingerprint(indexed[ref]), task_id, now))


def admit(db, scope, source_id, event, now):
    payload = json.loads(json.dumps(event.payload, sort_keys=True))
    for unit in evidence_units([{'event_id': event.event_id, 'evidence_ref': event.evidence_ref, 'payload': payload}]):
        db.execute('INSERT OR IGNORE INTO followup_event_units VALUES (?,?,?,?)', (event.event_id, scope, unit['ref'], fingerprint(unit)))
    historical = payload.get('historical_reconciliation', {})
    progress = payload.get('reconciliation_progress', {})
    coverage = payload.get('backfill_coverage', {})
    job = progress.get('job_id') or historical.get('job_id') or payload.get('job_id')
    if not job:
        return
    source_id = source_id + ':progress' if progress else historical.get('source_id') or coverage.get('source_id') or source_id
    keep = ('job_id','source_id','start','end','mode','listing_complete','content_gaps','collected_at','total_staged','consumed_through','remaining_staged','listing_tasks_complete','listing_tasks_total','total','content_gap_count','analysis','scanned_records','unique_original_units','undated_units','omitted_source_records','semantics')
    value = {key: (progress | coverage | historical)[key] for key in keep if key in (progress | coverage | historical)}
    old = db.execute('SELECT payload FROM followup_coverage WHERE scope=? AND job_id=? AND source_id=?', (scope, job, source_id)).fetchone()
    if old:
        value = json.loads(old['payload']) | value
    db.execute('INSERT INTO followup_coverage VALUES (?,?,?,?,?) ON CONFLICT(scope,job_id,source_id) DO UPDATE SET payload=excluded.payload,observed_at=excluded.observed_at',
        (scope, job, source_id, json.dumps(value), now))


def repair_unit_index(db, scope):
    changed = 0
    events = db.execute('''SELECT DISTINCT u.event_id FROM followup_event_units u WHERE u.scope=?
        AND NOT EXISTS (SELECT 1 FROM followup_unit_reviews r
            WHERE r.scope=u.scope AND r.ref=u.ref AND r.fingerprint=u.fingerprint)''', (scope,)).fetchall()
    for (event_id,) in events:
        event = db.execute('SELECT rowid AS record_id,* FROM source_events WHERE event_id=?', (event_id,)).fetchone()
        expected = {unit['ref']: fingerprint(unit) for unit in evidence_units([dict(event)])}
        actual = dict(db.execute('SELECT ref,fingerprint FROM followup_event_units WHERE event_id=?', (event['event_id'],)).fetchall())
        if expected == actual:
            continue
        db.execute('DELETE FROM followup_event_units WHERE event_id=?', (event['event_id'],))
        db.executemany('INSERT INTO followup_event_units VALUES (?,?,?,?)',
            [(event['event_id'], scope, ref, digest) for ref, digest in expected.items()])
        changed += 1
    return {'indexed_events_checked': len(events), 'indexed_events_repaired': changed,
            'review_acknowledgments_changed': 0}


def source_only_reconciliation(db, scope, updates, reviewed_refs, units):
    def external_ref(ref):
        return isinstance(ref, str) and (ref.startswith(('gmail:message:', 'drive:file:'))
            or re.fullmatch(r'slack:[CDG][A-Z0-9]+:\d+\.\d+', ref))

    def external_origin(origin):
        return origin.startswith(('gmail:thread:', 'drive:file:')) or external_ref(origin)

    supplied = {unit['ref'] for unit in units
        if external_ref(unit['ref']) and unit.get('source_role') == 'external_evidence'}
    accepted, held = [], set()
    for update in updates:
        key = update['origin_ref']+'#'+update['key']
        concerns = [row for target in (key, update['supersedes']) if target
            for row in db.execute('SELECT origin_ref,evidence_refs FROM followups WHERE scope=? AND source_key=?', (scope, target))]
        eligible = (external_origin(update['origin_ref']) and set(update['evidence_refs']) <= supplied
            and all(external_origin(candidate['origin_ref'])
                and all(external_ref(ref) for ref in json.loads(candidate['evidence_refs'])) for candidate in concerns))
        if eligible:
            accepted.append(update)
        else:
            held.update(update['evidence_refs'])
    return accepted, [ref for ref in reviewed_refs if ref in supplied and ref not in held]
