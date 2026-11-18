"""Compare Codex connector reads with direct first-party reads for one fixed window.

Usage: python tools/shadow_connectors.py CONFIG SOURCE_ID [SOURCE_ID ...] --output DIR [--hours 6]

Sources are constructed directly from the monitor config; no runtime database is
opened or written. The report holds identifiers and digests, not message text.
"""
import argparse
import copy
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from team_runtime.calendar_source import CalendarSource  # noqa: E402
from team_runtime.connected_content import body_text, slack_blocks  # noqa: E402
from team_runtime.connected_sources import ConnectedSource, NativeApps  # noqa: E402
from team_runtime.sources import SourceCoverageError, direct_connectors_for  # noqa: E402


AUTHOR_EMAIL = re.compile(r' <[^<>@\s]+@[^<>\s]+>(?= \((?:ID: )?[UWB][A-Z0-9]+\))')


class Recorder:
    def __init__(self, client):
        self.client, self.calls = client, []

    def start(self):
        self.client.start()

    def close(self):
        self.client.close()

    def read(self, tool, args, **identity):
        data = self.client.read(tool, args, **identity)
        self.calls.append((tool, copy.deepcopy(args), data))
        return data


def digest(value):
    if not isinstance(value, str):
        value = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def normalized(text):
    return re.sub(r'\s+', ' ', text or '').strip()


def observe(calls):
    """Return {identity class: {key: digest}} extracted from raw tool responses."""
    seen = {}

    def put(kind, key, value):
        seen.setdefault(kind, {})[json.dumps(key)] = digest(value)
    for tool, args, data in calls:
        if tool == 'gmail.search_emails':
            for row in data.get('emails', []):
                put('gmail_messages', row['id'], {k: row.get(k) for k in ('thread_id', 'from_', 'subject', 'email_ts', 'display_url')}
                    | {'labels': row.get('labels', row.get('label_ids'))})
        elif tool == 'gmail.batch_read_email_threads':
            for thread in data.get('responses', []):
                for message in thread.get('messages', []):
                    headers = {h['name'].lower(): h['value'] for h in message.get('payload', {}).get('headers', [])
                               if h['name'].lower() in ('from', 'to', 'date', 'subject')}
                    put('gmail_thread_messages', [thread['id'], message['id']], headers)
                    put('gmail_bodies', [thread['id'], message['id']], normalized(body_text(message.get('payload'))))
        elif tool == 'google_drive.search':
            for row in data.get('results', []):
                put('drive_files', row['id'], {k: row.get(k) for k in ('title', 'url', 'mime_type', 'updated_at')})
        elif tool == 'google_drive.fetch':
            put('drive_contents', args['url'], data.get('content'))
        elif tool in ('slack.slack_read_channel', 'slack.slack_search_public_and_private', 'slack.slack_read_thread'):
            raw = data.get('messages', data.get('results', ''))
            kind = {'slack.slack_read_thread': 'slack_thread_messages'}.get(tool, 'slack_messages')
            for key, block in slack_blocks(raw):
                if isinstance(key, tuple):
                    channel = key[0] or args.get('channel_id', '')
                    body = re.split(r'^(?:Context (?:before|after):)', block, flags=re.M)[0]
                    put(kind, [channel, key[1]], normalized(body))
                    put(kind + '_ignoring_author_email', [channel, key[1]], normalized(AUTHOR_EMAIL.sub('', body)))
            for block in re.split(r'(?=^### Result \d+ of \d+)', raw, flags=re.M)[1:]:
                hit = re.search(r'^Message_ts: (\d+\.\d+)', block, flags=re.M)
                channel = re.search(r'^Channel:.*?ID: ([CDG][A-Z0-9]+)', block, flags=re.M)
                if hit and channel:
                    sides = [re.findall(r'Message_ts: (\d+\.\d+)', part) for part in
                             (block.split('Context before:')[1].split('Context after:')[0] if 'Context before:' in block else '',
                              block.split('Context after:')[1] if 'Context after:' in block else '')]
                    put('slack_search_context_neighbours', [channel[1], hit[1]], sides)
        elif tool == 'google_calendar.list_calendars':
            for row in data.get('calendars', []):
                put('calendars', row['id'], {k: row.get(k) for k in ('summary', 'primary')})
        elif tool == 'google_calendar.search_events':
            for event in data.get('events', []):
                put('calendar_events', [args['calendar_id'], event['id']],
                    {k: event.get(k) for k in ('summary', 'status', 'start', 'end', 'location', 'my_response_status')})
                put('calendar_event_records', [args['calendar_id'], event['id']], event)
    return seen


def run(source_item, scope, client, window):
    recorder = Recorder(client)
    item = dict(source_item)
    polls, error = 0, None
    if item['kind'] == 'calendar':
        source = CalendarSource(item['id'], scope, item, recorder)
    else:
        item.update(historical_window=list(window), continuous_since=window[0])
        source = ConnectedSource(item['id'], scope, item, recorder)
    cursor = None
    started = time.monotonic()
    try:
        for polls in range(1, 16):
            batch = source.poll(cursor)
            if batch is None:
                break
            cursor = batch.cursor
            state = json.loads(cursor)
            if item['kind'] == 'calendar':
                if not state.get('calendars_pending'):
                    break
            elif state.get('covered_until', 0) >= window[1] and not state.get('pending_threads') and not state.get('pending_documents'):
                break
    except (SourceCoverageError, ValueError, OSError, KeyError) as caught:
        error = f'{type(caught).__name__}: {caught}'
    finally:
        client.close()
    return {'polls': polls, 'error': error, 'seconds': round(time.monotonic() - started, 1),
            'calls': [[tool, sorted(args)] for tool, args, _ in recorder.calls], 'observed': observe(recorder.calls)}


def compare(native, direct):
    report = {}
    for kind in sorted(set(native['observed']) | set(direct['observed'])):
        a, b = native['observed'].get(kind, {}), direct['observed'].get(kind, {})
        common = set(a) & set(b)
        union = set(a) | set(b)
        report[kind] = {'native': len(a), 'direct': len(b), 'common': len(common),
                        'identity_overlap_pct': round(100 * len(common) / len(union), 1) if union else 100.0,
                        'equal_content': sum(a[key] == b[key] for key in common),
                        'only_native': sorted(json.loads(key) for key in set(a) - set(b))[:50],
                        'only_direct': sorted(json.loads(key) for key in set(b) - set(a))[:50],
                        'content_differs': sorted(json.loads(key) for key in common if a[key] != b[key])[:50]}
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('config')
    parser.add_argument('sources', nargs='+')
    parser.add_argument('--output', required=True)
    parser.add_argument('--hours', type=float, default=6)
    options = parser.parse_args()
    config = json.loads(Path(options.config).read_text())
    output = Path(options.output)
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = int(time.time())
    window = (now - int(options.hours * 3600), now)
    items = {item['id']: item for item in config['sources']}
    summary = {}
    for source_id in options.sources:
        item = items[source_id]
        native = run(item, config['scope'], NativeApps(), window)
        direct = run(item, config['scope'], direct_connectors_for(config), window)
        report = {'source_id': source_id, 'kind': item['kind'], 'window': window, 'generated_at': now,
                  'native': {k: v for k, v in native.items() if k != 'observed'},
                  'direct': {k: v for k, v in direct.items() if k != 'observed'},
                  'comparison': compare(native, direct)}
        path = output / f'shadow-{source_id}-{now}.json'
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(report, stream, indent=1)
        summary[source_id] = {'native_error': native['error'], 'direct_error': direct['error'],
                              'polls': [native['polls'], direct['polls']],
                              'classes': {kind: {k: value[k] for k in ('native', 'direct', 'common', 'identity_overlap_pct', 'equal_content')}
                                          for kind, value in report['comparison'].items()}}
    print(json.dumps(summary, indent=1))


if __name__ == '__main__':
    main()
