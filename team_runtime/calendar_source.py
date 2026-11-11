from datetime import datetime, timedelta, timezone
import hashlib
import json

from .connected_content import TextBudget, content_fingerprint
from .models import SourceEvent
from .sources import SourceBatch, SourceCoverageError


class CalendarSource:
    def __init__(self, source_id, scope, config, client):
        self.source_id, self.scope, self.config, self.client = source_id, scope, config, client

    def close(self):
        self.client.close()

    def read(self, tool, args):
        return self.client.read(tool, {**args, 'link_id': self.config['link_id']},
                                expected_email=self.config['primary_calendar_id'])

    def poll(self, cursor):
        state = json.loads(cursor) if cursor else {}
        calendars, token = [], None
        for _ in range(10):
            args = {'max_results': 100}
            if token:
                args['next_page_token'] = token
            page = self.read('google_calendar.list_calendars', args)
            calendars.extend(page['calendars'])
            token = page.get('next_page_token')
            if not token:
                break
        if token:
            raise SourceCoverageError('calendar discovery exceeds 1000 calendars')
        primary = next((c['id'] for c in calendars if c.get('primary')), None)
        if primary != self.config['primary_calendar_id']:
            raise SourceCoverageError('calendar account identity changed')
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        lower = (today - timedelta(days=self.config.get('past_days', 30))).isoformat()
        upper = (today + timedelta(days=self.config.get('future_days', 180))).isoformat()
        entries = state.get('calendars', {})
        events = []
        sequence = state.get('sequence', 0) + 1

        def emit(key, payload):
            identity = f'{self.source_id}:{sequence}:{key}:{content_fingerprint(payload)}'
            events.append(SourceEvent(hashlib.sha256(identity.encode()).hexdigest(), key, sequence,
                {'kind': 'calendar_evidence', 'authority': 'untrusted_reference', **payload},
                f'calendar:{self.source_id}:{key}'))

        active_ids = {c['id'] for c in calendars}
        for missing in set(entries) - active_ids:
            emit(missing, {'calendar_id': missing, 'change': 'calendar_no_longer_visible',
                          'coverage': 'Access or membership changed; not proof of deletion.'})
            del entries[missing]
        ordered = sorted(calendars, key=lambda c: entries.get(c['id'], {}).get('checked_sequence', 0))
        for calendar in ordered[:self.config.get('pages_per_poll', 8)]:
            cid = calendar['id']
            entry = entries.setdefault(cid, {})
            scan = entry.get('scan') or {'lower': lower, 'upper': upper, 'token': None, 'seen': {}}
            args = {'calendar_id': cid, 'time_min': scan['lower'], 'time_max': scan['upper'],
                    'timezone_str': 'America/New_York', 'max_results': 50}
            if scan['token']:
                args['next_page_token'] = scan['token']
            page = self.read('google_calendar.search_events', args)
            known = entry.get('known', {})
            for event in page['events']:
                eid = event['id']
                digest = content_fingerprint(event)
                scan['seen'][eid] = digest
                if known.get(eid) != digest:
                    emit(cid + '/' + eid, {'calendar_id': cid, 'calendar_name': calendar.get('summary'),
                         'event_id': eid, 'change': 'observed_or_updated',
                         'event': TextBudget().take(json.dumps(event, ensure_ascii=False), 8000),
                         'coverage': 'Calendar evidence, not a newly assigned task. Dates and status come from the event.'})
                    known[eid] = digest
            scan['token'] = page.get('next_page_token')
            if not scan['token']:
                for missing in set(known) - set(scan['seen']):
                    emit(cid + '/' + missing, {'calendar_id': cid, 'event_id': missing,
                         'change': 'not_returned_in_completed_window', 'time_min': scan['lower'], 'time_max': scan['upper'],
                         'coverage': 'May be deleted, moved outside the window, or no longer accessible; not proof of cancellation.'})
                known = scan['seen']
                entry['completed_window'] = {'time_min': scan['lower'], 'time_max': scan['upper']}
                entry['last_complete_at'] = datetime.now(timezone.utc).isoformat()
                scan = None
            entry.update(known=known, scan=scan, checked_sequence=sequence, name=calendar.get('summary'))
        state.update(calendars=entries, sequence=sequence, calendars_discovered=len(calendars),
                     calendars_pending=sum(bool(e.get('scan')) or not e.get('completed_window') for e in entries.values()))
        return SourceBatch(json.dumps(state, sort_keys=True), tuple(events))
