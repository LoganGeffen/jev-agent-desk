"""Capture one read-only response per connector tool for format reference.

Usage: python tools/capture_connector_samples.py CONFIG OUTPUT_DIR [--transport native|direct]

CONFIG is a monitor config; link ids, the account and the Slack channel come from
its gmail, drive, calendar and first slack sources.

Responses contain private content; OUTPUT_DIR must be outside version control.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from team_runtime.connected_sources import NativeApps  # noqa: E402
from team_runtime.sources import SourceCoverageError, direct_connectors_for  # noqa: E402


def write(directory, name, value):
    path = directory / (name + '.json')
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        json.dump(value, stream, indent=1, ensure_ascii=False)
    os.chmod(path, 0o600)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('config')
    parser.add_argument('output')
    parser.add_argument('--transport', choices=('native', 'direct'), default='native')
    options = parser.parse_args()
    directory = Path(options.output) / options.transport
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    config = json.loads(Path(options.config).read_text())
    first = {}
    for item in config['sources']:
        first.setdefault(item['kind'], item)
    work = first['gmail']['account_email']
    gmail_link, drive_link = first['gmail']['link_id'], first['drive']['link_id']
    calendar_link = first['calendar']['link_id']
    slack_link, channel_id = first['slack']['link_id'], first['slack']['channel_id']
    client = NativeApps() if options.transport == 'native' else direct_connectors_for(config)
    now = int(time.time())
    six_hours = now - 6 * 3600
    results = {}

    def call(name, tool, args, **identity):
        try:
            data = client.read(tool, args, **identity)
            write(directory, name, data)
            results[name] = 'ok'
            return data
        except (SourceCoverageError, ValueError, OSError) as error:
            results[name] = f'{type(error).__name__}: {error}'
            client.close()
            return None

    try:
        if options.transport == 'native':
            client.start()
            write(directory, 'catalog', {tool: meta for tool, meta in client.catalog.items()
                                         if tool.split('.')[0] in ('gmail', 'google_drive', 'google_calendar', 'slack')})
        call('gmail.get_profile', 'gmail.get_profile', {'link_id': gmail_link}, expected_email=work)
        mail = call('gmail.search_emails', 'gmail.search_emails',
                    {'link_id': gmail_link, 'query': f'in:anywhere after:{six_hours} before:{now + 1}', 'max_results': 4},
                    expected_email=work)
        threads = list(dict.fromkeys(row['thread_id'] for row in (mail or {}).get('emails', []) if row.get('thread_id')))
        if threads:
            call('gmail.batch_read_email_threads', 'gmail.batch_read_email_threads',
                 {'link_id': gmail_link, 'thread_ids': threads[:2], 'max_messages': 6}, expected_email=work)
        drive = call('google_drive.search', 'google_drive.search',
                     {'link_id': drive_link, 'item_type': None, 'topn': 4, 'best_effort_fetch': False,
                      'special_filter_query_str': 'trashed = false'}, expected_email=work)
        call('google_drive.recent_documents', 'google_drive.recent_documents',
             {'link_id': drive_link, 'top_k': 3}, expected_email=work)
        documents = [row for row in (drive or {}).get('results', [])
                     if row.get('mime_type') == 'application/vnd.google-apps.document' and row.get('url')]
        if not documents:
            docs = call('google_drive.search.documents', 'google_drive.search',
                        {'link_id': drive_link, 'item_type': 'document', 'topn': 2, 'best_effort_fetch': False,
                         'special_filter_query_str': 'trashed = false'}, expected_email=work)
            documents = (docs or {}).get('results', [])
        if documents:
            call('google_drive.fetch', 'google_drive.fetch', {'link_id': drive_link, 'url': documents[0]['url']},
                 expected_email=work)
        calendars = call('google_calendar.list_calendars', 'google_calendar.list_calendars',
                         {'link_id': calendar_link, 'max_results': 100}, expected_email=work)
        if calendars:
            today = time.strftime('%Y-%m-%dT00:00:00+00:00', time.gmtime(now))
            later = time.strftime('%Y-%m-%dT00:00:00+00:00', time.gmtime(now + 14 * 86400))
            call('google_calendar.search_events', 'google_calendar.search_events',
                 {'link_id': calendar_link, 'calendar_id': work, 'time_min': today, 'time_max': later,
                  'timezone_str': 'America/New_York', 'max_results': 10}, expected_email=work)
        channel = call('slack.slack_read_channel', 'slack.slack_read_channel',
                       {'channel_id': channel_id, 'limit': 8, 'response_format': 'detailed'}, expected_link=slack_link)
        import re
        thread_ts = re.findall(r'Thread TS:\s*(\d+\.\d+)', (channel or {}).get('messages', ''))
        message_ts = re.findall(r'Message TS:\s*(\d+\.\d+)', (channel or {}).get('messages', ''))
        if thread_ts or message_ts:
            call('slack.slack_read_thread', 'slack.slack_read_thread',
                 {'channel_id': channel_id, 'message_ts': (thread_ts or message_ts)[0], 'limit': 30,
                  'response_format': 'detailed'}, expected_link=slack_link)
        call('slack.slack_search_public_and_private.dms', 'slack.slack_search_public_and_private',
             {'channel_types': 'im,mpim', 'content_types': 'messages', 'after': str(now - 2 * 86400),
              'before': str(now), 'filters': 'is:dm', 'keywords': [], 'natural_language_query': '',
              'sort': 'timestamp', 'sort_dir': 'desc', 'limit': 5, 'include_bots': True,
              'response_format': 'detailed', 'include_context': True, 'max_context_length': 2000},
             expected_link=slack_link)
        call('slack.slack_search_public_and_private.channels', 'slack.slack_search_public_and_private',
             {'channel_types': 'public_channel,private_channel', 'content_types': 'messages',
              'after': str(now - 86400), 'before': str(now),
              'filters': 'after:' + time.strftime('%Y-%m-%d', time.gmtime(now - 2 * 86400)), 'keywords': [],
              'natural_language_query': '', 'sort': 'timestamp', 'sort_dir': 'desc', 'limit': 5,
              'include_bots': True, 'response_format': 'detailed', 'include_context': True,
              'max_context_length': 2000}, expected_link=slack_link)
    finally:
        client.close()
        write(directory, 'summary', {'captured_at': now, 'results': results})
    print(json.dumps(results, indent=1))


if __name__ == '__main__':
    main()
