from __future__ import annotations

import json
import hashlib


COLLECTIONS = {'user_intents': 'user_intents', 'decisions': 'decisions',
               'commitments': 'commitments', 'pending_events': 'source_events',
               'findings': 'findings', 'holes': 'holes', 'tasks': 'tasks',
               'effects': 'effect_attempts', 'followups': 'followups', 'followup_history': 'followup_history', 'followup_coverage': 'followup_coverage', 'followup_classifications': 'followup_classifications'}
PAGE_BYTES = 12 * 1024
ROW_BYTES = 3 * 1024
DECODE_FIELDS = {'payload', 'value', 'evidence_refs', 'closure_evidence', 'source_record_refs'}
READ_SCHEMAS = {
    'team_recall': {'type': 'object', 'properties': {
        'collection': {'type': 'string', 'enum': list(COLLECTIONS)},
        'query': {'type': 'string', 'maxLength': 200, 'description': 'Literal words, all must match; no query returns history.'},
        'before': {'type': 'integer', 'minimum': 1},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 20}},
        'required': ['collection'], 'additionalProperties': False},
    'team_record': {'type': 'object', 'properties': {
        'collection': {'type': 'string', 'enum': list(COLLECTIONS)},
        'record_id': {'type': 'integer', 'minimum': 1},
        'version': {'type': 'string', 'description': 'Version returned by the first chunk; required when offset is nonzero.'},
        'offset': {'type': 'integer', 'minimum': 0}},
        'required': ['collection', 'record_id'], 'additionalProperties': False}}


def read(runtime, scope, tool, arguments):
    if not isinstance(arguments, dict):
        raise ValueError('arguments must be an object')
    schema = READ_SCHEMAS[tool]
    if set(arguments) - schema['properties'].keys() or set(schema['required']) - arguments.keys():
        raise ValueError('invalid memory arguments')
    if tool == 'team_recall':
        return runtime.memory_page(scope, **arguments)
    return runtime.memory_record(scope, **arguments)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def preview(row, budget=ROW_BYTES):
    original = encoded(row)
    if len(original.encode()) <= budget:
        return row
    keep = {key: value for key, value in row.items() if key.endswith('_id') or key in
            {'record_id', 'scope', 'revision', 'mandate_revision', 'authority', 'status',
             'work_status', 'evidence_ref', 'evidence_refs', 'source_ref', 'last_error',
             'last_success_at', 'last_poll_at', 'poll_count', 'accepted_events'}}
    if len(encoded(keep).encode()) > budget // 2:
        keep = {'record_id': row.get('record_id')}
    keep['preview'] = original.encode()[:budget // 3].decode('utf-8', errors='ignore')
    keep['content_omitted'] = True
    keep['record_bytes'] = len(original.encode())
    return keep


def native_voice_wrapper(text, source_ref):
    return (isinstance(text, str) and text.lstrip().startswith('<realtime_delegation>')
            and isinstance(source_ref, str) and source_ref.startswith('native-user:'))


def classify_authority(result):
    payload = result.get('payload')
    text = payload.get('text') if isinstance(payload, dict) else result.get('text')
    if native_voice_wrapper(text, result.get('source_ref', result.get('evidence_ref'))):
        result = {**result, 'authority': 'evidence_only', 'provenance': 'native_voice_wrapper'}
    return result


def unpack(row):
    result = dict(row)
    for key in DECODE_FIELDS & result.keys():
        if result[key] is not None:
            result[key] = json.loads(result[key])
    if 'source_key' in result and 'origin_ref' in result:
        result['key'] = result['source_key'][len(result['origin_ref'])+1:]
    if 'decision_key' in result:
        result['key'] = result['decision_key']
    return classify_authority(result)


def page(connection, scope, collection, *, query='', before=None, limit=8, current_only=False):
    if not isinstance(collection, str) or collection not in COLLECTIONS:
        raise ValueError('unknown memory collection')
    if not isinstance(query, str) or len(query) > 200 or len(query.split()) > 12:
        raise ValueError('query must be at most 200 characters')
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError('limit must be between 1 and 20')
    if before is not None and (type(before) is not int or not 1 <= before <= 2**63 - 1):
        raise ValueError('before must be a positive record ID')
    table = COLLECTIONS[collection]
    clauses, args = ['m.scope=?'], [scope]
    if current_only:
        if collection == 'followups':
            from .followup_classification import VISIBLE
            clauses.append(VISIBLE)
        filters = {'decisions': 'm.superseded_by IS NULL', 'commitments': "m.status='open'",
                   'pending_events': "m.disposition='pending'", 'findings': 'm.current=1', 'holes': 'm.current=1'}
        if collection in filters:
            clauses.append(filters[collection])
        if collection in {'findings', 'holes'}:
            text_column = 'text' if collection == 'findings' else 'description'
            clauses.append(f'''m.rowid IN (SELECT max(rowid) FROM {table}
                WHERE scope=? AND current=1 GROUP BY {text_column},evidence_refs)''')
            args.append(scope)
    if query:
        columns = [row[1] for row in connection.execute(f'PRAGMA table_info({table})') if row[2] == 'TEXT']
        searchable = [c for c in columns if c != 'scope']
        for term in query.split():
            clauses.append('(' + ' OR '.join(f'instr(lower(m.{c}),lower(?))>0' for c in searchable) + ')')
            args.extend([term] * len(searchable))
    where = ' AND '.join(clauses)
    grouped = current_only and collection in {'findings', 'holes'} and not query
    if grouped:
        latest = f'SELECT max(rowid) AS record_id FROM {table} WHERE scope=? AND current=1 GROUP BY {text_column},evidence_refs'
    else:
        total = connection.execute(f'SELECT count(*) FROM {table} m WHERE {where}', args).fetchone()[0]
    if before is not None:
        where += ' AND m.rowid<?'
        args.append(before)
    join = ' LEFT JOIN work_commits w ON w.commit_id=m.commit_id' if collection in {'findings', 'holes'} else ''
    extra = ',w.mandate_revision,w.status AS work_status' if join else ''
    if grouped:
        boundary = ' WHERE record_id<?' if before is not None else ''
        selected = f'SELECT record_id FROM latest{boundary} ORDER BY record_id DESC LIMIT ?'
        selected_args = [scope] + ([before] if before is not None else []) + [limit + 1]
        rows = connection.execute(f'WITH latest AS MATERIALIZED ({latest}) SELECT m.rowid AS record_id,m.*{extra},(SELECT count(*) FROM latest) AS grouped_total FROM {table} m{join} WHERE m.rowid IN ({selected}) ORDER BY m.rowid DESC', selected_args).fetchall()
        total = rows[0]['grouped_total'] if rows else connection.execute(f'SELECT count(*) FROM ({latest})', (scope,)).fetchone()[0]
        rows = [{key: row[key] for key in row.keys() if key != 'grouped_total'} for row in rows]
    else:
        rows = connection.execute(f'SELECT m.rowid AS record_id,m.*{extra} FROM {table} m{join} WHERE {where} ORDER BY m.rowid DESC LIMIT ?', args + [limit + 1]).fetchall()
    records, size = [], 0
    for row in rows[:limit]:
        item = unpack(row)
        if collection == 'followups':
            from .followup_classification import annotate
            item = annotate(connection, scope, item)
        item = preview(item)
        item_size = len(encoded(item).encode())
        if size + item_size > PAGE_BYTES:
            break
        records.append(item)
        size += item_size
    more = len(rows) > len(records)
    return {'collection': collection, 'records': records, 'total_matching': total,
            **({'registry_revision': connection.execute('SELECT coalesce(sum(revision),0)+(SELECT count(*) FROM followup_classifications WHERE scope=?) FROM followups WHERE scope=?', (scope,scope)).fetchone()[0]} if collection == 'followups' else {}),
            'next_before': records[-1]['record_id'] if more and records else None,
            'content_omitted': any(row.get('content_omitted') for row in records)}


def record(connection, scope, collection, record_id, *, offset=0, version=None):
    if not isinstance(collection, str) or collection not in COLLECTIONS or type(record_id) is not int or not 1 <= record_id <= 2**63 - 1:
        raise ValueError('invalid memory record')
    if type(offset) is not int or offset < 0:
        raise ValueError('offset must be nonnegative')
    table = COLLECTIONS[collection]
    join = ' LEFT JOIN work_commits w ON w.commit_id=m.commit_id' if collection in {'findings', 'holes'} else ''
    extra = ',w.mandate_revision,w.status AS work_status' if join else ''
    row = connection.execute(f'SELECT m.rowid AS record_id,m.*{extra} FROM {table} m{join} WHERE m.scope=? AND m.rowid=?', (scope, record_id)).fetchone()
    if row is None:
        raise KeyError('memory record unavailable in this scope')
    value = unpack(row)
    if collection == 'followups':
        from .followup_classification import annotate
        value = annotate(connection, scope, value)
    text = encoded(value)
    current_version = hashlib.sha256(text.encode()).hexdigest()
    if (offset or version is not None) and version != current_version:
        raise ValueError('memory record changed; restart from offset zero')
    chunk = text[offset:offset + 4000]
    end = offset + len(chunk)
    return {'collection': collection, 'record_id': record_id, 'encoding': 'JSON text; concatenate chunks before parsing',
            'offset': offset, 'text': chunk, 'version': current_version, 'total_characters': len(text),
            'next_offset': end if end < len(text) else None}


def working_context(connection, scope):
    values, windows = {}, {}
    for collection in ('user_intents', 'decisions', 'commitments', 'pending_events', 'findings', 'holes', 'followups'):
        result = page(connection, scope, collection, current_only=True)
        values[collection] = result['records']
        windows[collection] = {key: value for key, value in result.items() if key != 'records'}
        windows[collection]['included'] = len(result['records'])
    values['context_window'] = windows
    return values
