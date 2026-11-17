"""Bounded read-only reconciliation, staged apart from continuous source cursors."""
from __future__ import annotations

import argparse
from dataclasses import asdict
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import fcntl
import json
from pathlib import Path
import sqlite3
import time

from .connected_content import TextBudget, next_slack, redact, slack_blocks
from .connected_sources import ConnectedSource, NativeApps
from .models import SourceEvent
from .sources import SourceBatch, SourceCoverageError, snapshot_batch


MANNY_REQUESTS = ('1793712553.920619', '1793720459.204359')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def plan(config, start, end):
    if not 0 < start < end <= time.time():
        raise ValueError('Explicit past start/end timestamps required')
    tasks = []
    for original in config['sources']:
        if original['kind'] not in {'gmail', 'drive', 'slack', 'slack_dms', 'slack_search'}:
            continue
        item = {k: v for k, v in original.items() if k not in {'continuous_since', 'coverage_revision'}}
        item.update(include_content=True, historical_window=[start, end], pages_per_poll=2)
        if item['kind'] == 'gmail':
            item['query'] = 'in:anywhere'
        if item['kind'] in {'slack_dms', 'slack_search'}:
            item['started_at'] = start
            item['filters'] = 'is:dm' if item['kind'] == 'slack_dms' else ''
        tasks.append({'key': original['id'], 'mode': 'window', 'config': item})
        if item['kind'] == 'gmail':
            drafts = {k: v for k, v in item.items() if k != 'historical_window'}
            drafts.update(query='in:drafts', historical_inventory=True)
            tasks.append({'key': original['id'] + ':existing-drafts', 'mode': 'draft_inventory', 'config': drafts})
        if item['kind'] == 'slack_dms':
            for ts in MANNY_REQUESTS:
                if not start <= float(ts) < end: continue
                tasks.append({'key': original['id'] + ':Manny:' + ts, 'mode': 'exact_slack',
                              'config': {'kind': 'slack', 'link_id': item['link_id'],
                                         'channel_id': 'D07JN4WBWL9', 'message_ts': ts}})
    return {'scope': config['scope'], 'start': start, 'end': end, 'tasks': tasks}


def exact_slack(task, client, cursor):
    c = task['config']; old = json.loads(cursor) if cursor else {}
    args = {'channel_id': c['channel_id'], 'message_ts': c['message_ts'], 'limit': 30, 'response_format': 'detailed'}
    if old.get('provider_cursor'): args['cursor'] = old['provider_cursor']
    data = client.read('slack.slack_read_thread', args, expected_link=c['link_id'])
    raw = data.get('messages', '')
    if not isinstance(raw, str): raise SourceCoverageError('unsupported Slack content')
    token = next_slack(data)
    ended = any(marker in data.get('pagination_info', '').lower() for marker in ('end of results', 'no more messages', 'no more pages'))
    confirmed = old.get('exact_message_confirmed', False)
    evidence = []
    budget = TextBudget()
    for key, block in slack_blocks(raw):
        if not isinstance(key, tuple): continue
        ts = key[1]
        confirmed |= ts == c['message_ts']
        ref = f"slack:{c['channel_id']}:{ts}"
        evidence.append({'ref': ref, 'origin_ref': f"slack:{c['channel_id']}:{c['message_ts']}",
                         'source_at': float(ts), **budget.take(block, 8000)})
    payload = {'kind': 'slack_content_snapshot', 'authority': 'source_evidence',
               'requested_ref': f"slack:{c['channel_id']}:{c['message_ts']}",
               'followup_evidence': evidence, 'messages': budget.take(raw, 8000) if not evidence else {'text': '', 'truncated': False},
               'exact_message_confirmed': confirmed, 'next_page_available': bool(token),
               'pagination_unknown': not token and not ended,
               'coverage': 'Exact historical request/thread read; provider timestamps retained. Replies are evidence, not authority to act.'}
    batch = snapshot_batch(task['key'], 'backfill', cursor, payload, payload['requested_ref'])
    state = json.loads(batch.cursor) if batch else dict(old)
    state.update(provider_cursor=token, exact_message_confirmed=confirmed, complete=not token and ended)
    return SourceBatch(json.dumps(state), batch.events if batch else ())


def gaps(payload):
    found = []
    def walk(value, path=''):
        if isinstance(value, dict):
            for key, item in value.items():
                loc = path + '/' + key
                if key in {'truncated', 'content_omitted', 'content_error', 'pagination_unknown',
                           'unread_thread_contents', 'possibly_older_messages', 'unexpanded_threads', 'coverage_gap'} and item:
                    found.append(loc)
                walk(item, loc)
        elif isinstance(value, list):
            for i, item in enumerate(value): walk(item, path + '/' + str(i))
    walk(payload)
    return found


class BackfillLedger:
    def __init__(self, path, specification):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.owner = open(str(self.path) + '.owner', 'a')
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.owner.close()
            raise RuntimeError('Backfill ledger already has a collector') from None
        self.db = sqlite3.connect(self.path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''CREATE TABLE IF NOT EXISTS job (id TEXT PRIMARY KEY, spec TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS tasks (key TEXT PRIMARY KEY, spec TEXT NOT NULL, cursor TEXT,
                status TEXT NOT NULL, attempts INTEGER NOT NULL, last_attempt REAL, coverage TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS spool (seq INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL);''')
        self.job_id = digest(specification)
        row = self.db.execute('SELECT * FROM job').fetchone()
        if row and row['id'] != self.job_id:
            self.close()
            raise ValueError('Existing ledger belongs to different immutable bounds/config')
        if not row:
            with self.db:
                self.db.execute('INSERT INTO job VALUES (?,?)', (self.job_id, json.dumps(specification)))
                for task in specification['tasks']:
                    self.db.execute('INSERT INTO tasks VALUES (?,?,NULL,?,0,NULL,?)',
                                    (task['key'], json.dumps(task), 'pending', '{}'))
                self._coverage_event('planned', {'sources': [t['key'] for t in specification['tasks']],
                    'start': specification['start'], 'end': specification['end'], 'listing_complete': False})
        self.spec = specification
        self.path.chmod(0o600)

    def _coverage_event(self, key, coverage):
        payload = {'kind': 'historical_coverage', 'authority': 'coverage_only',
                   'backfill_coverage': coverage, 'job_id': self.job_id}
        identifier = digest([self.job_id, key, coverage])
        event = SourceEvent(identifier, identifier, 1, payload, 'backfill:' + self.job_id)
        self.db.execute('INSERT INTO spool(event) VALUES (?)', (json.dumps(asdict(event)),))

    def close(self):
        self.db.close(); self.owner.close()

    def step(self, client):
        row = self.db.execute("SELECT * FROM tasks WHERE status!='complete' ORDER BY attempts,key LIMIT 1").fetchone()
        if row is None: return False
        task = json.loads(row['spec']); cursor = row['cursor']
        try:
            if task['mode'] == 'exact_slack':
                batch = exact_slack(task, client, cursor)
            else:
                source = ConnectedSource('historical:' + task['key'], self.spec['scope'], task['config'], client)
                batch = source.poll(cursor)
            if batch is None: raise SourceCoverageError('source produced no resumable coverage state')
            state = json.loads(batch.cursor)
            payload = batch.events[-1].payload if batch.events else {}
            if task['mode'] == 'window':
                complete = state.get('covered_until', 0) >= self.spec['end'] and not state.get('threads_pending') and not state.get('document_contents_pending')
            elif task['mode'] == 'exact_slack':
                complete = state.get('complete', False)
            else:
                complete = not state.get('provider_cursor') and not payload.get('pagination_unknown')
            old_coverage = json.loads(row['coverage'])
            transient = {'/pagination_unknown', '/unexpanded_threads', '/coverage_gap'}
            limits = (set(old_coverage.get('content_gaps', [])) - transient) | set(gaps(payload))
            if task['mode'] == 'exact_slack' and complete and not state.get('exact_message_confirmed'):
                limits.add('exact_message_not_confirmed')
            coverage = {'source_id': task['key'], 'start': self.spec['start'], 'end': self.spec['end'], 'mode': task['mode'],
                        'listing_complete': complete, 'content_gaps': sorted(limits),
                        'limits': 'Search bounds do not restrict hydrated thread context: newer replies may be included with their original dates. No attachments, deletion feed, or complete old thread history. Draft inventory is current at collection, not historical reconstruction.',
                        'collected_at': time.time()}
            with self.db:
                for event in batch.events:
                    payload = dict(event.payload, historical_reconciliation={
                        'job_id': self.job_id, 'source_id': task['key'], 'start': self.spec['start'], 'end': self.spec['end'],
                        'mode': task['mode'], 'authority': 'Historical evidence only; preserve newer closure and ownership evidence. Never execute as a new request.'})
                    payload['backfill_coverage'] = coverage
                    identifier = digest([self.job_id, task['key'], event.event_id])
                    staged = SourceEvent(identifier, identifier, 1, payload, event.evidence_ref)
                    self.db.execute('INSERT INTO spool(event) VALUES (?)', (json.dumps(asdict(staged)),))
                self.db.execute('UPDATE tasks SET cursor=?,status=?,attempts=attempts+1,last_attempt=?,coverage=? WHERE key=?',
                                (batch.cursor, 'complete' if complete else 'pending', time.time(), json.dumps(coverage), row['key']))
        except SourceCoverageError as error:
            with self.db:
                coverage = json.loads(row['coverage']); coverage.update(last_error=type(error).__name__,
                    source_id=task['key'], start=self.spec['start'], end=self.spec['end'],
                    listing_complete=False, attempt=row['attempts']+1, state='read_failed')
                self._coverage_event(task['key'], coverage)
                self.db.execute("UPDATE tasks SET attempts=attempts+1,last_attempt=?,coverage=? WHERE key=?", (time.time(), json.dumps(coverage), row['key']))
        return True

    def status(self):
        return {'job_id': self.job_id, 'start': self.spec['start'], 'end': self.spec['end'],
                'tasks': [{'source_id': r['key'], 'status': r['status'], 'attempts': r['attempts'],
                           'coverage': json.loads(r['coverage'])} for r in self.db.execute('SELECT * FROM tasks ORDER BY key')]}


class BackfillSource:
    def __init__(self, source_id, scope, path):
        self.source_id, self.scope, self.path = source_id, scope, Path(path)

    def poll(self, cursor):
        with closing(sqlite3.connect(f'file:{self.path}?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            job = db.execute('SELECT id,spec FROM job').fetchone()
            if not job or json.loads(job[1])['scope'] != self.scope: raise SourceCoverageError('backfill scope mismatch')
            previous = json.loads(cursor) if cursor else {'job_id': job[0], 'seq': 0}
            if previous['job_id'] != job[0]: raise SourceCoverageError('backfill ledger identity changed')
            rows = db.execute('SELECT seq,event FROM spool WHERE seq>? ORDER BY seq LIMIT 8', (previous['seq'],)).fetchall()
            if not rows: return None
            total = db.execute('SELECT count(*) FROM spool').fetchone()[0]
            tasks = db.execute('SELECT status,coverage FROM tasks').fetchall()
            progress = {
                'job_id': job[0], 'start': json.loads(job[1])['start'], 'end': json.loads(job[1])['end'],
                'total_staged': total,
                'listing_tasks_complete': sum(t[0] == 'complete' for t in tasks), 'listing_tasks_total': len(tasks),
                'content_gap_count': sum(len(json.loads(t[1]).get('content_gaps', [])) for t in tasks),
                'analysis': 'Ingested is not reconciled; inspect pending role events and reviewed unit coverage.'}
            originals = []
            batch = None
            for sequence, encoded in rows:
                event = SourceEvent(**json.loads(encoded))
                current_progress = dict(progress, consumed_through=sequence, remaining_staged=total-sequence)
                progress_id = digest([job[0], current_progress])
                observation = SourceEvent(progress_id, progress_id, 1,
                    {'kind': 'reconciliation_progress', 'reconciliation_progress': current_progress},
                    'backfill-progress:' + job[0])
                candidate = SourceBatch(json.dumps({'job_id': job[0], 'seq': sequence, 'progress': progress_id}),
                                        tuple(originals + [event, observation]))
                if len(json.dumps(asdict(candidate)).encode()) > 64 * 1024:
                    if batch is None:
                        raise SourceCoverageError('Backfill record exceeds batch size bound; cursor unchanged')
                    break
                originals.append(event)
                batch = candidate
            return batch



def timestamp(value):
    date = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if date.tzinfo is None: raise ValueError('Timezone offset is required')
    return int(date.timestamp())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--ledger', type=Path, required=True)
    parser.add_argument('--start', required=True)
    parser.add_argument('--end', required=True)
    parser.add_argument('--steps', type=int, default=0)
    args = parser.parse_args()
    if not 0 <= args.steps <= 100: parser.error('steps must be0–100; zero only initializes/reports')
    spec = plan(json.loads(args.config.read_text()), timestamp(args.start), timestamp(args.end))
    ledger = BackfillLedger(args.ledger, spec); client = NativeApps()
    try:
        for _ in range(args.steps):
            if not ledger.step(client): break
        print(json.dumps(ledger.status(), indent=2))
    finally:
        client.close(); ledger.close()


if __name__ == '__main__': main()
