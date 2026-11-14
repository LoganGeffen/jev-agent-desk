from __future__ import annotations

import json


LABELS = ('candidate', 'context_only', 'duplicate')
FIELDS = {'source_key', 'revision', 'classification', 'duplicate_of', 'evidence_refs', 'reason'}
VISIBLE = """NOT EXISTS (SELECT 1 FROM followup_classifications fc
    WHERE fc.scope=m.scope AND fc.source_key=m.source_key AND fc.candidate_revision=m.revision
      AND fc.classification IN ('context_only','duplicate')
      AND fc.rowid=(SELECT max(newer.rowid) FROM followup_classifications newer
          WHERE newer.scope=m.scope AND newer.source_key=m.source_key))"""


def create_schema(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS followup_classifications (
        scope TEXT NOT NULL, source_key TEXT NOT NULL, candidate_revision INTEGER NOT NULL,
        batch_id TEXT NOT NULL, classification TEXT NOT NULL, duplicate_of TEXT,
        evidence_refs TEXT NOT NULL, reason TEXT NOT NULL, reviewed_at REAL NOT NULL,
        UNIQUE(scope,source_key,batch_id));
        CREATE INDEX IF NOT EXISTS followup_classifications_candidate
        ON followup_classifications(scope,source_key);
    ''')


def schema(candidates, units):
    refs = [unit['ref'] for unit in units]
    keys = [item['source_key'] for item in candidates
            if set(json.loads(item['evidence_refs']) if isinstance(item['evidence_refs'], str) else item['evidence_refs']) & set(refs)]
    properties = {'source_key': {'type':'string'}, 'revision': {'type':'integer','minimum':1},
        'classification': {'type':'string','enum':list(LABELS)},
        'duplicate_of': {'type':['string','null']},
        'evidence_refs': {'type':'array','items':{'type':'string'},'minItems':1,'maxItems':8},
        'reason': {'type':'string','minLength':1,'maxLength':800}}
    if keys:
        properties['source_key']['enum'] = keys
        properties['duplicate_of']['enum'] = [None, *keys]
    if refs:
        properties['evidence_refs']['items']['enum'] = refs
    return {'type':'array','maxItems':min(24,len(keys)) if refs else 0,
        'items': {'type':'object','properties':properties,'required':sorted(FIELDS),'additionalProperties':False}}


def validate(reviews, candidates, units):
    indexed = {item['source_key']: item for item in candidates}
    refs = {unit['ref'] for unit in units}
    if not isinstance(reviews, list) or len(reviews) > 24:
        raise ValueError('invalid candidate review batch')
    seen = set()
    for review in reviews:
        if not isinstance(review, dict) or set(review) != FIELDS:
            raise ValueError('invalid candidate review fields')
        key = review['source_key']
        if key not in indexed or key in seen or type(review['revision']) is not int or review['revision'] != indexed[key]['revision']:
            raise ValueError('candidate review revision not supplied')
        seen.add(key)
        evidence = review['evidence_refs']
        original = indexed[key]['evidence_refs']
        if isinstance(original, str): original = json.loads(original)
        if not isinstance(evidence, list) or not 1 <= len(evidence) <= 8 or any(ref not in refs for ref in evidence) or not set(evidence) & set(original):
            raise ValueError('candidate review requires its supplied original evidence')
        if review['classification'] not in LABELS or not isinstance(review['reason'], str) or not 1 <= len(review['reason']) <= 800:
            raise ValueError('invalid candidate review classification')
        canonical = review['duplicate_of']
        if review['classification'] == 'duplicate':
            if canonical not in indexed or canonical == key:
                raise ValueError('duplicate requires distinct supplied canonical candidate')
            canonical_refs = indexed[canonical]['evidence_refs']
            if isinstance(canonical_refs, str): canonical_refs = json.loads(canonical_refs)
            if not set(evidence) & set(original) & set(canonical_refs):
                raise ValueError('duplicate requires shared original concern evidence')
        elif canonical is not None:
            raise ValueError('only duplicate review may name canonical candidate')
    hidden = {row['source_key'] for row in reviews if row['classification'] != 'candidate'}
    if any(row['duplicate_of'] in hidden for row in reviews if row['classification'] == 'duplicate'):
        raise ValueError('duplicate canonical cannot be hidden or chained')
    return reviews


def apply(db, scope, batch_id, reviews, candidates, units, now):
    validate(list(reviews), candidates, units)
    for review in reviews:
        current = db.execute('SELECT revision FROM followups WHERE scope=? AND source_key=?', (scope, review['source_key'])).fetchone()
        if current is None or current['revision'] != review['revision']:
            raise ValueError('candidate changed since review')
        canonical = review['duplicate_of']
        if canonical:
            expected = next(row for row in candidates if row['source_key'] == canonical)
            row = db.execute(f'SELECT revision FROM followups m WHERE scope=? AND source_key=? AND {VISIBLE}', (scope, canonical)).fetchone()
            if row is None or row['revision'] != expected['revision']:
                raise ValueError('duplicate canonical must remain current and visible')
        if review['classification'] != 'candidate':
            dependents = db.execute('''SELECT 1 FROM followup_classifications fc JOIN followups f
                ON f.scope=fc.scope AND f.source_key=fc.source_key AND f.revision=fc.candidate_revision
                WHERE fc.scope=? AND fc.duplicate_of=? AND fc.rowid=(SELECT max(n.rowid)
                    FROM followup_classifications n WHERE n.scope=fc.scope AND n.source_key=fc.source_key) LIMIT 1''',
                (scope, review['source_key'])).fetchone()
            if dependents:
                raise ValueError('canonical candidate has visible duplicate relationships')
    for review in reviews:
        db.execute('INSERT OR IGNORE INTO followup_classifications VALUES (?,?,?,?,?,?,?,?,?)',
            (scope, review['source_key'], review['revision'], batch_id, review['classification'], review['duplicate_of'],
             json.dumps(review['evidence_refs']), review['reason'], now))


def counts(db, scope):
    total = db.execute('SELECT count(*) FROM followups WHERE scope=?', (scope,)).fetchone()[0]
    rows = db.execute('''SELECT fc.classification,count(*) AS n FROM followups f JOIN followup_classifications fc
        ON fc.scope=f.scope AND fc.source_key=f.source_key AND fc.candidate_revision=f.revision
        WHERE f.scope=? AND fc.rowid=(SELECT max(n.rowid) FROM followup_classifications n
            WHERE n.scope=f.scope AND n.source_key=f.source_key) GROUP BY fc.classification''', (scope,)).fetchall()
    labels = {row['classification']:row['n'] for row in rows}
    excluded = labels.get('context_only',0)+labels.get('duplicate',0)
    return {'total':total,'reviewed_current_revision':sum(labels.values()),'unreviewed_or_changed':total-sum(labels.values()),
            'by_classification':labels,'shortlist_total':total-excluded,'excluded_from_shortlist':excluded,
            'semantics':'Review labels affect visibility only; statuses and original evidence remain unchanged. Unreviewed or changed candidates remain visible.'}


def annotate(db, scope, row):
    latest = db.execute('SELECT rowid AS record_id,* FROM followup_classifications WHERE scope=? AND source_key=? ORDER BY rowid DESC LIMIT 1',
                        (scope, row['source_key'])).fetchone()
    if latest:
        value = dict(latest)
        value['evidence_refs'] = json.loads(value['evidence_refs'])
        row['candidate_review'] = value | {'effective':value['candidate_revision'] == row['revision']}
    return row
