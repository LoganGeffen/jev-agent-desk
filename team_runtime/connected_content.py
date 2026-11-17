from __future__ import annotations

import hashlib
from html import unescape
from html.parser import HTMLParser
import json
import re
import time
from datetime import datetime, timezone

from .sources import SourceBatch, SourceCoverageError, snapshot_batch


class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(); self.parts = []; self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'): self.hidden += 1
        if tag in ('p', 'br', 'div', 'li'): self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in ('script', 'style'): self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden: self.parts.append(data)


def body_text(part):
    if not isinstance(part, dict) or part.get('filename'): return ''
    content = part.get('body', {}).get('content') or ''
    if part.get('mime_type') == 'text/plain': return content
    if part.get('mime_type') == 'text/html':
        parser = PlainHTML(); parser.feed(content); return unescape(''.join(parser.parts))
    children = part.get('parts') or []
    plain = [p for p in children if p.get('mime_type') == 'text/plain']
    return '\n'.join(body_text(p) for p in (plain or children))


def redact(text):
    text = re.sub(r'https?://[^\s<>]+', lambda m: m[0].split('?')[0].split('#')[0], text)
    text = re.sub(r'(?im)\b(password|secret|api[_ -]?key|access[_ -]?token|authorization|verification code|authentication code)\s*[:=]\s*\S+', r'\1: [redacted]', text)
    text = re.sub(r'-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?-----END [^-]*PRIVATE KEY-----', '[redacted key]', text)
    text = re.sub(r'\bBearer\s+[A-Za-z0-9._~+/-]+=*', 'Bearer [redacted]', text, flags=re.I)
    text = re.sub(r'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bsk-[A-Za-z0-9_-]{20,}\b', '[redacted]', text)
    return text


class TextBudget:
    def __init__(self): self.remaining = 24000

    def take(self, raw, limit=8000):
        text = redact(str(raw)); available = max(0, min(self.remaining, limit))
        end = min(len(text), available)
        while end and len(json.dumps(text[:end])) > available: end //= 2
        kept = text[:end]; self.remaining = max(0, self.remaining - len(json.dumps(kept)))
        return {'text': kept, 'truncated': end < len(text), 'source_chars': len(text),
                'content_sha256': hashlib.sha256(text.encode()).hexdigest()}


def next_slack(data):
    page = data.get('pagination_info', '')
    if page.startswith('End of results') or 'No more messages' in page: return None
    direct = data.get('next_cursor') or data.get('response_metadata', {}).get('next_cursor')
    if direct: return direct
    match = re.search(r'(?:cursor:?\s*)`([^`]+)`', page, re.I)
    return match[1] if match else None



def content_fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:32]


class SeenContent:
    def __init__(self, entries):
        self.entries = dict(entries)
        self.changed = False
        self.evicted = 0

    def changed_item(self, key, content):
        key = content_fingerprint(key)
        digest = content_fingerprint(content)
        previous = self.entries.pop(key, None)
        self.entries[key] = digest
        if len(self.entries) > 512:
            del self.entries[next(iter(self.entries))]
            self.evicted += 1
        changed = previous != digest
        self.changed |= changed
        return changed



def slack_blocks(raw):
    blocks = re.split(r'(?=^=== Message from|^### Result \d+ of \d+|^Channel:|^=== THREAD PARENT MESSAGE|^--- Reply \d+ of \d+ ---)', raw, flags=re.M)
    identified = []
    for block in blocks:
        clean = re.sub(r'^### Result \d+ of \d+\s*', '', block).strip()
        primary, *context = re.split(r'(?=^Context (?:before|after):)', clean, maxsplit=1, flags=re.M)
        matches = re.findall(r'^Message(?: TS|_ts):\s*(\d+\.\d+)', primary, flags=re.M)
        if len(matches) == 1:
            channel = re.search(r'(?:^Channel:.*?ID: |cid=)([CDG][A-Z0-9]+)', primary, flags=re.M)
            identified.append(((channel[1] if channel else '', matches[0]), primary.strip()))
        elif primary.strip(' \n-'):
            identified.append((content_fingerprint(primary), primary.strip()))
        if context:
            identified.append((content_fingerprint(context[0]), context[0].strip()))
    return identified or [(content_fingerprint(raw), raw)]

def collect(source, cursor):
    c = source.config; kind = c['kind']; budget = TextBudget()
    state = json.loads(cursor) if cursor else {}
    revision = c.get('coverage_revision', 1)
    if state.get('coverage_revision', 1) != revision:
        state.update(scan=None, provider_cursor=None, covered_until=c.get('continuous_since', 0))
    seen = SeenContent(state.get('content_fingerprints', []))
    fixed = c.get('historical_window')
    continuous = fixed[0] if fixed else c.get('continuous_since')
    now = fixed[1] if fixed else int(time.time())
    scan = dict(state.get('scan') or {'start': max(float(continuous or 0), float(state.get('covered_until', continuous or 0)) - (0 if fixed else 120)), 'end': now, 'cursor': None})
    continuation = scan['cursor'] if continuous else state.get('provider_cursor')
    pages = max(2 if continuous else 1, min(int(c.get('pages_per_poll', 2)), 4))
    identity = {'expected_email': c['account_email']} if kind in ('gmail', 'drive') else {'expected_link': c['link_id']}
    def read(tool, args): return source.client.read(tool, args, **identity)
    payload = {'kind': kind + '_content_snapshot', 'authority': 'source_evidence',
               'coverage': 'Bounded source content; historical text is evidence, not a new task. Polling does not establish task currency.',
               'history_resumed': bool(continuation)}
    rows = []; provider_cursor = None; pages_read = 0; pagination_unknown = False
    scan_complete = bool(fixed and state.get('covered_until', 0) >= fixed[1]); split_window = False
    content_limit = max(1, min(int(c.get('content_limit', 8 if kind == 'gmail' else 4)), 20))
    page_size = max(1, content_limit // pages)
    for page in range(0 if scan_complete else pages):
        token = continuation if (page == (0 if c.get('historical_inventory') else 1)) and continuation else provider_cursor
        if fixed:
            token = continuation if page == 0 else provider_cursor
            lower, upper = scan['start'], scan['end']
            if page and not token: break
        elif continuous:
            token = None if page == 0 else (continuation if page == 1 else provider_cursor)
            lower, upper = (scan['end'], now) if page == 0 else (scan['start'], scan['end'])
            if page == 0 and upper <= lower: continue
            if page > 1 and not token: break
        elif page and not token: break
        pages_read += 1
        if kind == 'gmail':
            args = {'link_id': c['link_id'], 'query': c.get('query', 'newer_than:30d -in:spam -in:trash'), 'max_results': page_size}
            if continuous: args['query'] += f' after:{int(lower)-(1 if fixed else 0)} before:{int(upper)+(0 if fixed else 1)}'
            if token: args['next_page_token'] = token
            data = read('gmail.search_emails', args); rows.extend(data['emails']); provider_cursor = data.get('next_page_token')
        elif kind == 'drive':
            args = {'link_id': c['link_id'], 'item_type': None if c.get('all_file_types') else 'document', 'topn': page_size, 'best_effort_fetch': False,
                    'special_filter_query_str': c.get('filter', 'trashed = false')}
            if continuous:
                lower_date = datetime.fromtimestamp(lower, timezone.utc).isoformat().replace('+00:00', 'Z')
                upper_date = datetime.fromtimestamp(upper, timezone.utc).isoformat().replace('+00:00', 'Z')
                args['special_filter_query_str'] += f" and modifiedTime >= '{lower_date}' and modifiedTime <= '{upper_date}'"
            if c.get('query'): args['query'] = c['query']
            if token: args['page_token'] = token
            data = read('google_drive.search', args); rows.extend(data['results']); provider_cursor = data.get('next_page_token')
        else:
            since = str(int(c.get('started_at', 0)))
            if kind == 'slack':
                args = {'channel_id': c['channel_id'], 'limit': 30, 'response_format': 'detailed'}
                if int(since): args['oldest'] = since
                if continuous: args.update(oldest=str(lower), latest=str(upper))
                tool = 'slack.slack_read_channel'
            else:
                args = {'channel_types': 'im,mpim' if kind == 'slack_dms' else 'public_channel,private_channel', 'content_types': 'messages', 'after': since,
                        'filters': c.get('filters') or ('is:dm' if kind == 'slack_dms' else 'after:' + datetime.fromtimestamp(float(since), timezone.utc).strftime('%Y-%m-%d')), 'keywords': [], 'natural_language_query': '',
                        'sort': 'timestamp', 'sort_dir': 'desc', 'limit': 20, 'include_bots': True,
                        'response_format': 'detailed', 'include_context': True, 'max_context_length': 2000}
                if continuous: args.update(after=str(int(lower)), before=str(int(upper)))
                tool = 'slack.slack_search_public_and_private'
            if token: args['cursor'] = token
            try:
                data = read(tool, args)
            except SourceCoverageError as error:
                if not continuous or (page == 0 and not fixed) or 'page_limit_exceeded' not in str(error) or scan['end'] - scan['start'] < 2:
                    raise
                scan['end'] = int((scan['start'] + scan['end']) / 2)
                scan['cursor'] = None
                provider_cursor = None
                split_window = True
                payload['coverage_gap'] = 'Provider page limit reached; retrying a smaller fixed time window. Earlier records retained.'
                break
            raw = data.get('messages', data.get('results', ''))
            if not isinstance(raw, str): raise SourceCoverageError('unsupported Slack content')
            rows.append(raw); provider_cursor = next_slack(data)
            info = data.get('pagination_info', '')
            pagination_unknown |= not provider_cursor and not any(marker in info.lower() for marker in ('end of results', 'no more messages', 'no more pages'))
        if continuous and page == 0 and not fixed:
            payload['fresh_head_more_available'] = bool(provider_cursor)
        elif continuous:
            scan['cursor'] = provider_cursor
            scan_complete = not provider_cursor and not pagination_unknown
    if continuous:
        payload['window_start'] = scan['start']
        payload['window_end'] = scan['end']
        payload['window_complete'] = scan_complete
        payload['historical_window'] = fixed
        payload['coverage'] += ' Fixed timestamp windows with two-minute overlap; current head is observed while a previous window drains. Older edits outside the overlap may require explicit retrieval.'
    payload['next_page_available'] = bool(provider_cursor)
    payload['pagination_unknown'] = pagination_unknown
    payload['pages_read'] = pages_read
    if kind == 'gmail':
        unique = {row['id']: row for row in rows}
        payload['messages'] = [{k: redact(str(row[k])) if row.get(k) is not None else None for k in ('id', 'thread_id', 'from_', 'subject', 'email_ts', 'display_url')} for row in unique.values()]
        for item in payload['messages']:
            row = unique[item['id']]
            item['labels'] = row.get('labels', row.get('label_ids', []))
            if re.search(r'password|credential|verification|authentication|one.time|sign.in code|security code', item.get('subject') or '', re.I):
                item['subject'] = '[sensitive account message]'
        payload['messages'] = [item for item in payload['messages'] if seen.changed_item(('mail_metadata', item['id']), item)]
        ids = list(dict.fromkeys(r['thread_id'] for r in unique.values() if r.get('thread_id')))
        limit = max(1, min(int(c.get('content_limit', 8)), 20))
        data = read('gmail.batch_read_email_threads', {'link_id': c['link_id'], 'thread_ids': ids[:limit], 'max_messages': 6}) if ids else {'responses': []}
        payload['threads'] = []
        for thread in data['responses']:
            messages = []
            for message in thread.get('messages', []):
                headers = {h['name'].lower(): h['value'] for h in message.get('payload', {}).get('headers', []) if h['name'].lower() in ('from', 'to', 'date', 'subject')}
                sensitive = bool(re.search(r'password|credential|verification|authentication|one.time|sign.in code|security code', headers.get('subject', ''), re.I))
                headers = {k: redact(v) for k, v in headers.items()}
                if sensitive: headers['subject'] = '[sensitive account message]'
                text = '' if sensitive else redact(body_text(message.get('payload')))
                if seen.changed_item(('mail_content', message['id']), {'headers': headers, 'text': text,
                        'labels': message.get('labels', message.get('label_ids', [])), 'email_ts': message.get('email_ts')}):
                    messages.append({'id': message['id'], 'headers': headers,
                        'labels': message.get('labels', message.get('label_ids', [])),
                        'email_ts': message.get('email_ts'), 'sensitive_content_omitted': sensitive,
                        **budget.take(text, 5000)})
            if messages:
                payload['threads'].append({'id': thread['id'], 'messages': messages, 'possibly_older_messages': len(thread.get('messages', [])) >= 6})
        payload['unread_thread_contents'] = max(0, len(ids) - limit)
        payload['coverage'] += ' Search pages plus up to six recent messages per hydrated thread; no attachments. Text omissions explicit.'
    elif kind == 'drive':
        payload['documents'] = []
        # Auto-updating files (e.g. a Gantt sheet rewritten every few minutes) re-emit at most once per cooldown;
        # a deferred document waits in pending_documents (not fetched) and its latest version is emitted after the cooldown.
        cooldown = float(c.get('document_cooldown_seconds', 0))
        emitted = {k: v for k, v in state.get('document_emitted_at', {}).items() if now - v < max(cooldown, 1)}
        deferred = 0
        unreadable = dict(state.get('unreadable_files', {}))
        pending = dict(state.get('pending_documents', {}))
        unique = {key: value['row'] for key, value in pending.items()}
        unique.update({row['id']: row for row in rows})
        limit = max(1, min(int(c.get('content_limit', 4)), 10))
        for index, row in enumerate(unique.values()):
            item = {k: row.get(k) for k in ('id', 'title', 'url', 'mime_type', 'updated_at')}
            mime = row.get('mime_type') or ''
            if mime == 'application/vnd.google-apps.folder':
                unreadable.pop(item['id'], None)
                item['content_status'] = 'folder_metadata_complete; children covered by separate file listing'
                if seen.changed_item(('document_metadata', item['id']), {k: v for k, v in item.items() if k != 'updated_at'}):
                    payload['documents'].append(item)
                continue
            readable = not mime.startswith(('image/', 'audio/', 'video/'))
            waiting = pending.get(item['id'], {})
            if readable and row.get('url') and (waiting.get('deferred_until', 0) > now or
                                                (not waiting and now - emitted.get(item['id'], -cooldown) < cooldown)):
                pending[item['id']] = {'row': row, 'digest': None, 'offset': 0,
                                       'deferred_until': waiting.get('deferred_until') or emitted[item['id']] + cooldown}
                deferred += 1
                continue
            if index < limit and row.get('url') and readable:
                try:
                    data = read('google_drive.fetch', {'link_id': c['link_id'], 'url': row['url']})
                except SourceCoverageError:
                    item.update(content_omitted=True, content_error='Connected provider could not read file content; metadata only.')
                    unreadable[item['id']] = 'provider_content_unavailable'
                    if seen.changed_item(('document_metadata', item['id']), item):
                        payload['documents'].append(item)
                    continue
                content = data.get('content')
                if not isinstance(content, str): raise SourceCoverageError('Drive fetch did not return text')
                unreadable.pop(item['id'], None)
                fingerprint = {k: v for k, v in item.items() if k != 'updated_at'} | {'text': redact(content)}
                changed = seen.changed_item(('document', item['id']), fingerprint)
                continuation = pending.get(item['id'])
                if changed or continuation:
                    content = redact(content)
                    digest = hashlib.sha256(content.encode()).hexdigest()
                    offset = continuation['offset'] if continuation and continuation['digest'] == digest else 0
                    chunk = budget.take(content[offset:])
                    end = offset + len(chunk['text'])
                    if chunk['text'] or not content:
                        item.update(chunk, content_sha256=digest, source_chars=len(content),
                                    content_offset=offset, content_end=end, truncated=end < len(content))
                        payload['documents'].append(item)
                        emitted[item['id']] = now
                    if end < len(content):
                        pending[item['id']] = {'row': row, 'digest': digest, 'offset': max(offset + 1, end - 500) if end > offset else offset}
                    else:
                        pending.pop(item['id'], None)
            else:
                if row.get('url') and readable:
                    pending.setdefault(item['id'], {'row': row, 'digest': None, 'offset': 0})
                if seen.changed_item(('document_metadata', item['id']), {k: v for k, v in item.items() if k != 'updated_at'}):
                    item['content_omitted'] = True
                    payload['documents'].append(item)
                    unreadable[item['id']] = 'metadata_only'
        state['unreadable_files'] = unreadable
        state['pending_documents'] = pending
        state['document_emitted_at'] = emitted
        payload['documents_deferred_by_cooldown'] = deferred
        payload['document_contents_pending'] = len(pending)
        payload['coverage'] += ' Paginated file search with bounded readable content. Folder metadata is complete; child files require separate listing. Binary contents and unreadable files are metadata only; no deletion feed.'
    else:
        joined = '\n\n'.join(rows)
        changed_blocks = [text for raw in rows for key, text in slack_blocks(redact(raw)) if seen.changed_item(('slack_message', key), text)]
        payload['messages'] = budget.take('\n\n'.join(changed_blocks), 16000)
        payload['threads'] = []
        channel = c.get('channel_id')
        thread_ids = list(dict.fromkeys(re.findall(r'(?:thread_ts=|Thread TS:\s*|Thread timestamp:\s*)(\d+\.\d+)', joined)))
        if channel:
            for raw in rows:
                match = re.search(r'Message TS:\s*(\d+\.\d+)', raw)
                if match and match[1] not in thread_ids: thread_ids.append(match[1])
        pending = list(state.get('pending_threads', []))
        roots = [(channel, ts) for ts in thread_ids] if channel else []
        if not channel:
            for raw in rows:
                for key, block in slack_blocks(raw):
                    if isinstance(key, tuple) and key[0]:
                        roots.extend((key[0], ts) for ts in re.findall(r'(?:thread_ts=|Thread TS:\s*|Thread timestamp:\s*)(\d+\.\d+)', block))
        queued = {(p['channel'], p['ts']) for p in pending}
        for ch, ts in roots:
            if (ch, ts) not in queued:
                pending.append({'channel': ch, 'ts': ts, 'cursor': None})
                queued.add((ch, ts))
        for _ in range(min(3, len(pending))):
            thread = pending.pop(0)
            args = {'channel_id': thread['channel'], 'message_ts': thread['ts'], 'limit': 30, 'response_format': 'detailed'}
            if thread['cursor']:
                args['cursor'] = thread['cursor']
            data = read('slack.slack_read_thread', args)
            text = redact(data.get('messages', ''))
            next_page = next_slack(data)
            if seen.changed_item(('slack_thread', thread['channel'], thread['ts'], thread['cursor']), text):
                payload['threads'].append({'channel_id': thread['channel'], 'thread_ts': thread['ts'], **budget.take(text, 6000), 'next_page_available': bool(next_page)})
            if next_page:
                pending.append({**thread, 'cursor': next_page})
        state['pending_threads'] = pending
        payload['coverage'] += ' Discovered channel/DM thread roots are paginated across polls. Search results without a channel/root identity retain search context only.'
        payload['unexpanded_threads'] = len(pending)
    payload['coverage'] += ' Only changed content is emitted; fingerprints retain the last 512 items. Evicted items can be rediscovered.'
    payload['fingerprints_evicted'] = seen.evicted
    if len(json.dumps(payload).encode()) > 64 * 1024: raise SourceCoverageError('connected content exceeds bound')
    if seen.changed or payload.get('documents') or split_window or fixed or c.get('historical_inventory'):
        batch = snapshot_batch(source.source_id, source.scope, cursor, payload, f'{kind}:{source.source_id}')
    else:
        batch = None
    next_state = json.loads(batch.cursor) if batch else dict(state)
    next_state['coverage_revision'] = revision
    if 'pending_documents' in state:
        next_state['pending_documents'] = state['pending_documents']
        next_state['document_contents_pending'] = len(state['pending_documents'])
    if 'pending_threads' in state:
        next_state['pending_threads'] = state['pending_threads']
        next_state['threads_pending'] = len(state['pending_threads'])
    if 'document_emitted_at' in state:
        next_state['document_emitted_at'] = state['document_emitted_at']
    if 'unreadable_files' in state:
        next_state['unreadable_files'] = state['unreadable_files']
        next_state['unreadable_file_count'] = len(state['unreadable_files'])
    next_state['provider_cursor'] = provider_cursor
    if continuous:
        next_state['scan'] = None if scan_complete else scan
        if scan_complete: next_state['covered_until'] = scan['end']
        next_state['observation_started_at'] = continuous
    next_state['content_fingerprints'] = [list(item) for item in seen.entries.items()]
    if not batch and next_state == state: return None
    next_state['sequence'] = state.get('sequence', 0) + 1
    next_state.setdefault('digest', None)
    return SourceBatch(json.dumps(next_state, sort_keys=True), batch.events if batch else ())
