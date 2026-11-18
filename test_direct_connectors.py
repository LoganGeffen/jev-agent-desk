import base64
import json
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from team_runtime.calendar_source import CalendarSource
from team_runtime.connected_content import body_text, next_slack, slack_blocks
from team_runtime.connected_sources import ConnectedSource, NativeApps
from team_runtime.direct_connectors import DirectConnectors
from team_runtime.sources import SourceCoverageError, sources_from_config

ACCOUNT = 'user@example.test'
TOKEN = 'synthetic-access-token'
REFRESH = 'synthetic-refresh-token'


def b64(text, encoding='utf-8'):
    return base64.urlsafe_b64encode(text.encode(encoding)).decode().rstrip('=')


class FakeHTTP:
    """Routes requests to (status, body) answers keyed by path."""

    def __init__(self):
        self.requests = []
        self.routes = {}
        self.identity = {'gmail': ACCOUNT, 'drive': ACCOUNT, 'calendar': ACCOUNT}
        self.refreshes = 0

    def __call__(self, method, url, headers, body, timeout):
        parsed = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(parsed.query)
        self.requests.append((method, parsed.netloc + parsed.path, query, headers))
        if parsed.netloc == 'oauth2.googleapis.com':
            self.refreshes += 1
            form = urllib.parse.parse_qs(body.decode())
            assert form['refresh_token'] == [REFRESH]
            return 200, {}, json.dumps({'access_token': TOKEN, 'expires_in': 3600}).encode()
        if parsed.netloc != 'slack.com':
            assert headers['Authorization'] == 'Bearer ' + TOKEN
        path = parsed.path
        if path.endswith('/gmail/v1/users/me/profile'):
            return self.json({'emailAddress': self.identity['gmail']})
        if path == '/drive/v3/about':
            return self.json({'user': {'emailAddress': self.identity['drive']}})
        if path == '/calendar/v3/calendars/primary':
            return self.json({'id': self.identity['calendar']})
        for prefix, handler in self.routes.items():
            if path.startswith(prefix):
                answer = handler(query, path)
                return answer if isinstance(answer, tuple) else self.json(answer)
        raise AssertionError('unrouted ' + url)

    @staticmethod
    def json(value, status=200):
        return status, {}, json.dumps(value).encode()


class FakeSlack:
    def __init__(self, http):
        self.users = {'U1': {'id': 'U1', 'real_name': 'Ada Lovelace', 'profile': {'real_name': 'Ada Lovelace', 'email': 'ada@example.test'}},
                      'U2': {'id': 'U2', 'is_bot': True, 'team_id': 'T1', 'profile': {'real_name': 'Builder', 'bot_id': 'B9'}}}
        self.team = 'T1'
        self.error = None
        self.history_pages = {None: ([{'ts': '1700000300.000200', 'user': 'U1', 'text': 'second <@U2>',
                                       'reply_count': 2, 'thread_ts': '1700000300.000200', 'latest_reply': '1700000400.000100',
                                       'reactions': [{'name': 'heart', 'count': 1}]},
                                      {'ts': '1700000200.000100', 'user': 'U2', 'text': '',
                                       'files': [{'name': 'plot.png', 'id': 'F1', 'mimetype': 'image/png', 'size': 207 * 1024}]}], 'page2'),
                              'page2': ([{'ts': '1700000100.000100', 'bot_id': 'B7', 'text': 'from a bot',
                                          'attachments': [{'pretext': 'Pull request opened', 'title': 'Fix', 'title_link': 'https://example.test/pr'}]}], None)}
        self.search_pages = 3
        self.context_calls, self.context_error, self.match_extra = [], None, {}
        self.context = {'D1': [{'ts': '1700000330.000100', 'user': 'U2', 'text': 'much earlier &amp; more'},
                               {'ts': '1700000340.000100', 'user': 'U2', 'text': 'earlier'},
                               {'ts': '1700000345.000100', 'user': 'U1', 'text': 'parent', 'reply_count': 3, 'thread_ts': '1700000345.000100'},
                               {'ts': '1700000350.000100', 'user': 'U1', 'text': 'dm hello'},
                               {'ts': '1700000355.000100', 'user': 'U2', 'text': 'later'},
                               {'ts': '1700009999.000100', 'user': 'U2', 'text': 'hours later'}]}
        self.threads = {('C5', '1700000300.000200'): [
            {'ts': '1700000300.000200', 'user': 'U1', 'text': 'root', 'reply_count': 2, 'thread_ts': '1700000300.000200'},
            {'ts': '1700000360.000100', 'user': 'U2', 'text': 'reply in channel', 'thread_ts': '1700000300.000200'},
            {'ts': '1700000370.000100', 'user': 'U1', 'text': 'second reply', 'thread_ts': '1700000300.000200'}]}
        http.routes['/api/'] = self.answer

    def answer(self, query, path):
        method = path.rsplit('/', 1)[1]
        if self.error:
            return self.error
        if method == 'auth.test':
            return {'ok': True, 'team_id': self.team, 'user_id': 'U1', 'url': 'https://workspace.example.test/'}
        if method == 'users.info':
            return {'ok': True, 'user': self.users[query['user'][0]]}
        if method == 'conversations.info':
            return {'ok': True, 'channel': {'id': query['channel'][0], 'name': 'dev-hq'}}
        if method == 'conversations.members':
            return {'ok': True, 'members': ['U1'] if query['channel'][0] == 'D9' else ['U2', 'U1']}
        if method == 'conversations.history' and 'inclusive' in query:
            self.context_calls.append((method, query['channel'][0], query['oldest'][0], query['latest'][0]))
            if self.context_error:
                return self.context_error
            return {'ok': True, 'messages': list(reversed(self.context.get(query['channel'][0], []))), 'has_more': False}
        if method == 'conversations.replies' and 'inclusive' in query:
            self.context_calls.append((method, query['channel'][0], query['ts'][0]))
            return {'ok': True, 'messages': self.threads.get((query['channel'][0], query['ts'][0]), []), 'has_more': False}
        if method == 'conversations.history':
            messages, cursor = self.history_pages[query.get('cursor', [None])[0]]
            return {'ok': True, 'messages': messages, 'has_more': bool(cursor),
                    'response_metadata': {'next_cursor': cursor or ''}}
        if method == 'conversations.replies':
            ts = query['ts'][0]
            parent = {'ts': ts, 'user': 'U1', 'text': 'root', 'reply_count': 1, 'thread_ts': ts}
            return {'ok': True, 'messages': [parent, {'ts': '1700000400.000100', 'user': 'U2', 'text': 'reply text', 'thread_ts': ts}],
                    'has_more': False}
        if method == 'search.messages':
            page = int(query['page'][0])
            self.last_query = query['query'][0]
            matches = [
                {'ts': '1700000350.000100', 'user': 'U1', 'text': 'dm hello', 'permalink': 'https://workspace.example.test/archives/D1/p1700000350000100',
                 'channel': {'id': 'D1', 'is_im': True}},
                {'ts': '1700000355.000100', 'user': 'U2', 'text': 'later', 'permalink': 'https://workspace.example.test/archives/D1/p1700000355000100',
                 'channel': {'id': 'D1', 'is_im': True}, 'attachments': [{'from_url': 'https://x.test', 'text': 'unfurl'}]},
                {'ts': '1700000360.000100', 'user': 'U2', 'text': 'reply in channel',
                 'permalink': 'https://workspace.example.test/archives/C5/p1700000360000100?thread_ts=1700000300.000200',
                 'channel': {'id': 'C5', 'name': 'general'}},
                {'ts': '1700000365.000100', 'user': 'U1', 'text': 'note to self',
                 'permalink': 'https://workspace.example.test/archives/D9/p1700000365000100', 'channel': {'id': 'D9', 'is_im': True}},
                {'ts': '1600000000.000100', 'user': 'U1', 'text': 'outside window', 'permalink': 'https://x/p',
                 'channel': {'id': 'D1', 'is_im': True}},
            ]
            matches = [{**match, **self.match_extra.get(match['ts'], {})} for match in matches]
            return {'ok': True, 'messages': {'matches': matches if page == 1 else [], 'paging': {'page': page, 'pages': self.search_pages}}}
        raise AssertionError(method)


class DirectTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        (root / 'google').mkdir()
        (root / 'google' / (ACCOUNT + '.json')).write_text(json.dumps({
            'client_id': 'cid', 'client_secret': 'csecret', 'refresh_token': REFRESH,
            'token_uri': 'https://oauth2.googleapis.com/token'}))
        self.slack_path = root / 'slack.json'
        self.slack_path.write_text(json.dumps({'token': 'xoxp-synthetic', 'team_id': 'T1', 'user_id': 'U1'}))
        self.http = FakeHTTP()
        self.client = DirectConnectors(credential_dir=root / 'google', slack_token_path=self.slack_path,
                                       transport=self.http, accounts={'link-cal': ACCOUNT},
                                       slack_team_ids={'slack-link': 'T1'})

    def tearDown(self):
        self.temporary.cleanup()


class GoogleTests(DirectTestCase):
    def test_allowlist_blocks_mutation_before_any_request(self):
        with self.assertRaises(ValueError):
            self.client.read('gmail.send_email', {}, expected_email=ACCOUNT)
        self.assertEqual(self.http.requests, [])

    def test_missing_credentials_are_unauthorized(self):
        with self.assertRaisesRegex(SourceCoverageError, 'unauthorized'):
            self.client.read('gmail.search_emails', {'query': ''}, expected_email='other@example.test')
        self.assertEqual(self.http.requests, [])

    def test_identity_mismatch_rejects_before_tool_call(self):
        for tool, service in (('gmail.search_emails', 'gmail'), ('google_drive.search', 'drive'),
                              ('google_calendar.list_calendars', 'calendar')):
            self.http.identity[service] = 'intruder@example.test'
            with self.assertRaisesRegex(SourceCoverageError, 'identity changed'):
                self.client.read(tool, {}, expected_email=ACCOUNT)
            self.http.identity[service] = ACCOUNT
        self.assertFalse(any('/messages' in r[1] or '/files' in r[1] or 'calendarList' in r[1] for r in self.http.requests))

    def test_token_refreshed_once_and_never_in_errors(self):
        self.http.routes['/gmail/v1/users/me/messages'] = lambda q, p: {'messages': []}
        self.client.read('gmail.search_emails', {'query': 'x'}, expected_email=ACCOUNT)
        self.client.read('gmail.search_emails', {'query': 'y'}, expected_email=ACCOUNT)
        self.assertEqual(self.http.refreshes, 1)
        self.http.routes['/gmail/v1/users/me/messages'] = lambda q, p: (401, {}, b'{"error": {}}')
        with self.assertRaises(SourceCoverageError) as caught:
            self.client.read('gmail.search_emails', {'query': 'z'}, expected_email=ACCOUNT)
        self.assertIn('unauthorized', str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertNotIn(REFRESH, str(caught.exception))

    def test_gmail_search_maps_connector_fields_and_pagination(self):
        def messages(query, path):
            if path.endswith('/messages'):
                self.assertEqual(query['includeSpamTrash'], ['true'])
                self.assertEqual(query['maxResults'], ['2'])
                self.assertEqual(query['pageToken'], ['p1'])
                return {'messages': [{'id': 'm1'}, {'id': 'gone'}], 'nextPageToken': 'p2'}
            if path.endswith('/gone'):
                return 404, {}, b'{}'
            self.assertEqual(query['format'], ['metadata'])
            return {'id': 'm1', 'threadId': 't1', 'labelIds': ['INBOX', 'UNREAD'], 'snippet': 's', 'internalDate': '0',
                    'payload': {'headers': [{'name': 'From', 'value': '"Doe, Jane" <jane@example.test>'},
                                            {'name': 'Subject', 'value': '=?UTF-8?B?SGVsbG8=?='},
                                            {'name': 'Date', 'value': 'Tue, 17 Nov 2026 15:52:28 -0500'}]}}
        self.http.routes['/gmail/v1/users/me/messages'] = messages
        data = self.client.read('gmail.search_emails', {'link_id': 'x', 'query': 'in:anywhere after:1', 'max_results': 2,
                                                        'next_page_token': 'p1'}, expected_email=ACCOUNT)
        self.assertEqual(data['next_page_token'], 'p2')
        self.assertEqual(data['emails'], [{
            'id': 'm1', 'thread_id': 't1', 'from_': '"Doe, Jane" jane@example.test', 'to': [], 'cc': [],
            'subject': 'Hello', 'snippet': 's', 'labels': ['INBOX', 'UNREAD'], 'email_ts': '2026-11-17T15:52:28-05:00',
            'display_url': 'https://mail.google.com/mail/u/?authuser=user%40example.test#all/m1', 'display_title': 'Hello'}])

    def test_gmail_threads_decode_parts_and_keep_recent_messages(self):
        def message(index):
            return {'id': f'm{index}', 'threadId': 't1', 'labelIds': ['INBOX'], 'internalDate': str(index),
                    'payload': {'mimeType': 'multipart/alternative', 'headers': [{'name': 'Subject', 'value': f's{index}'}],
                                'body': {'size': 0},
                                'parts': [{'partId': '0', 'mimeType': 'text/plain',
                                           'headers': [{'name': 'Content-Type', 'value': 'text/plain; charset="iso-8859-1"'}],
                                           'body': {'size': 5, 'data': b64(f'café {index}', 'latin-1')}},
                                          {'partId': '1', 'mimeType': 'application/pdf', 'filename': 'a.pdf',
                                           'body': {'attachmentId': 'att'}}]}}
        self.http.routes['/gmail/v1/users/me/threads/'] = lambda q, p: {'id': 't1', 'historyId': '9', 'messages': [message(i) for i in range(8)]}
        data = self.client.read('gmail.batch_read_email_threads', {'thread_ids': ['t1'], 'max_messages': 6}, expected_email=ACCOUNT)
        messages = data['responses'][0]['messages']
        self.assertEqual([m['id'] for m in messages], ['m2', 'm3', 'm4', 'm5', 'm6', 'm7'])
        self.assertEqual(messages[0]['label_ids'], ['INBOX'])
        self.assertEqual(body_text(messages[-1]['payload']), 'café 7')
        self.assertIsNone(messages[-1]['payload']['parts'][1]['body']['content'])

    def test_drive_search_builds_query_and_maps_rows(self):
        seen = []

        def files(query, path):
            seen.append(query)
            return {'files': [{'id': 'f1', 'name': 'Plan', 'mimeType': 'application/vnd.google-apps.document',
                               'modifiedTime': '2026-11-17T22:19:14.139Z', 'webViewLink': 'https://docs.google.com/document/d/f1/edit'}],
                    'nextPageToken': 'n2'}
        self.http.routes['/drive/v3/files'] = files
        data = self.client.read('google_drive.search', {'item_type': 'document', 'topn': 4, 'page_token': 'n1',
                                                        'special_filter_query_str': "trashed = false and modifiedTime >= 'a'"},
                                expected_email=ACCOUNT)
        self.assertEqual(seen[0]['q'], ["(trashed = false and modifiedTime >= 'a') and mimeType = 'application/vnd.google-apps.document'"])
        self.assertEqual(seen[0]['orderBy'], ['modifiedTime desc'])
        self.assertEqual(seen[0]['pageToken'], ['n1'])
        self.assertEqual(seen[0]['corpora'], ['allDrives'])
        self.assertEqual(data['next_page_token'], 'n2')
        self.assertEqual({k: data['results'][0][k] for k in ('id', 'title', 'url', 'mime_type', 'updated_at')},
                         {'id': 'f1', 'title': 'Plan', 'url': 'https://docs.google.com/document/d/f1/edit',
                          'mime_type': 'application/vnd.google-apps.document', 'updated_at': '2026-11-17T22:19:14.139Z'})
        self.client.read('google_drive.search', {'query': "Bob's plan"}, expected_email=ACCOUNT)
        self.assertEqual(seen[1]['q'], ["fullText contains 'Bob\\'s plan'"])
        self.assertNotIn('orderBy', seen[1])
        with self.assertRaisesRegex(SourceCoverageError, 'parameter_validation_failed'):
            self.client.read('google_drive.search', {'item_type': 'video'}, expected_email=ACCOUNT)

    def test_drive_fetch_routes_by_type(self):
        types = {'doc1234567890': 'application/vnd.google-apps.document', 'sheet1234567890': 'application/vnd.google-apps.spreadsheet',
                 'text1234567890': 'text/markdown', 'pdf1234567890': 'application/pdf'}
        downloads = []

        def files(query, path):
            file_id = path.split('/')[4]
            if path.endswith('/export'):
                downloads.append(('export', query['mimeType'][0]))
                return 200, {}, ('﻿body of ' + file_id).encode()
            if query.get('alt') == ['media']:
                downloads.append(('media', file_id))
                return 200, {}, b'# notes'
            return {'id': file_id, 'name': file_id, 'mimeType': types[file_id], 'webViewLink': 'https://x/' + file_id}
        self.http.routes['/drive/v3/files/'] = files
        sheet_access = {'allowed': True}

        def sheets(query, path):
            if not sheet_access['allowed']:
                return 403, {}, b'{"error": {}}'
            if path.endswith('values:batchGet'):
                self.assertEqual(query['ranges'], ["'Tasks'", "'Bob''s'"])
                return {'valueRanges': [{'values': [['WBS', 'Name'], ['1', 'Plan, draft']]}, {'values': [['x']]}]}
            return {'sheets': [{'properties': {'title': 'Tasks'}}, {'properties': {'title': "Bob's"}},
                               {'properties': {'title': 'Chart', 'sheetType': 'OBJECT'}}]}
        self.http.routes['/v4/spreadsheets/'] = sheets
        doc = self.client.read('google_drive.fetch', {'url': 'https://docs.google.com/document/d/doc1234567890/edit?usp=drivesdk'}, expected_email=ACCOUNT)
        self.assertEqual(doc['content'], '﻿body of doc1234567890')
        sheet = self.client.read('google_drive.fetch', {'url': 'https://docs.google.com/spreadsheets/d/sheet1234567890/edit'}, expected_email=ACCOUNT)
        self.assertEqual(sheet['content'], '# Sheet: Tasks\nWBS,Name\n1,"Plan, draft"\n\n\x0c# Sheet: Bob\'s\nx\n')
        sheet_access['allowed'] = False
        self.client.read('google_drive.fetch', {'url': 'https://docs.google.com/spreadsheets/d/sheet1234567890/edit'}, expected_email=ACCOUNT)
        text = self.client.read('google_drive.fetch', {'url': 'https://drive.google.com/file/d/text1234567890/view'}, expected_email=ACCOUNT)
        self.assertEqual(text['content'], '# notes')
        with self.assertRaisesRegex(SourceCoverageError, 'unsupported_content'):
            self.client.read('google_drive.fetch', {'url': 'https://drive.google.com/file/d/pdf1234567890/view'}, expected_email=ACCOUNT)
        self.assertEqual(downloads, [('export', 'text/plain'), ('export', 'text/csv'), ('media', 'text1234567890')])

    def test_event_description_follows_connector_markdown(self):
        from team_runtime.direct_connectors import html_markdown
        self.assertEqual(html_markdown(''), '\n\n')
        self.assertEqual(html_markdown('<p>' + 'word ' * 20 + '</p>'),
                         ' '.join(['word'] * 15) + '\n' + ' '.join(['word'] * 5) + '\n\n')
        self.assertEqual(html_markdown('<p><br>Join<br>---<br><a href="https://x.test/a">https://x.test/a</a> and <a href="https://y.test">here</a></p>'),
                         '  \nJoin  \n\\---  \n<https://x.test/a> and [here](https://y.test)\n\n')
        self.assertEqual(html_markdown('Observance\nTo hide | observances ' + 'word ' * 20),
                         'Observance To hide | observances ' + 'word ' * 20 + '\n\n')

    def test_calendar_mapping_uses_link_account_and_connector_names(self):
        self.http.routes['/calendar/v3/users/me/calendarList'] = lambda q, p: {'items': [
            {'id': ACCOUNT, 'summary': ACCOUNT, 'primary': True, 'accessRole': 'owner', 'colorId': '1'},
            {'id': 'shared#cal', 'summary': 'Shared', 'accessRole': 'reader'}], 'nextPageToken': None}

        def events(query, path):
            self.assertIn('/calendars/shared%23cal/events', path)
            self.assertEqual(query['timeMin'], ['2026-11-01T00:00:00-04:00'])
            self.assertEqual(query['singleEvents'], ['true'])
            return {'items': [{'id': 'e1', 'summary': 'Holiday', 'start': {'date': '2026-11-26'}, 'end': {'date': '2026-11-27'},
                               'htmlLink': 'https://www.google.com/calendar/event?eid=abc', 'transparency': 'transparent',
                               'organizer': {'email': 'shared#cal', 'self': True}, 'description': 'Public holiday',
                               'attendees': [{'email': ACCOUNT, 'self': True, 'responseStatus': 'accepted'}],
                               'attachments': [{'fileUrl': 'https://docs.test/d', 'title': 'Notes', 'mimeType': 'text/plain', 'iconLink': 'i', 'fileId': 'd'}]}],
                    'nextPageToken': 'e2'}
        self.http.routes['/calendar/v3/calendars/'] = events
        calendars = self.client.read('google_calendar.list_calendars', {'link_id': 'link-cal'})
        self.assertEqual(calendars['calendars'][1], {'id': 'shared#cal', 'summary': 'Shared', 'access_role': 'reader',
                                                     'primary': False, 'color_id': None, 'background_color': None})
        data = self.client.read('google_calendar.search_events', {'link_id': 'link-cal', 'calendar_id': 'shared#cal',
                                                                  'time_min': '2026-11-01T00:00:00', 'timezone_str': 'America/New_York'})
        event = data['events'][0]
        self.assertEqual((event['start'], event['end'], event['my_response_status'], event['description']),
                         ('2026-11-26T00:00:00', '2026-11-27T00:00:00', 'accepted', 'Public holiday\n\n'))
        self.assertEqual(event['url'], 'https://www.google.com/calendar/event?eid=abc&ctz=America/New_York')
        self.assertEqual(data['next_page_token'], 'e2')
        self.assertEqual(event['attachments'], [{'file_url': 'https://docs.test/d', 'title': 'Notes', 'mime_type': 'text/plain', 'icon_link': 'i'}])

    def test_google_error_mapping(self):
        cases = [((403, b'{"error": {"errors": [{"reason": "rateLimitExceeded"}]}}'), 'rate_limited'),
                 ((429, b'{}'), 'rate_limited'), ((403, b'{"error": {}}'), 'permission_denied'),
                 ((400, b'{}'), 'parameter_validation_failed'), ((500, b'oops'), 'read failed')]
        for (status, body), message in cases:
            self.http.routes['/gmail/v1/users/me/messages'] = lambda q, p, s=status, b=body: (s, {}, b)
            with self.assertRaisesRegex(SourceCoverageError, message):
                self.client.read('gmail.search_emails', {'query': 'x'}, expected_email=ACCOUNT)

    def test_unresolvable_account_is_rejected(self):
        with self.assertRaisesRegex(SourceCoverageError, 'identity required'):
            self.client.read('google_drive.search', {'link_id': 'unknown'})


class SlackTests(DirectTestCase):
    def setUp(self):
        super().setUp()
        self.slack = FakeSlack(self.http)

    def test_missing_token_and_team_mismatch(self):
        self.slack_path.unlink()
        with self.assertRaisesRegex(SourceCoverageError, 'unauthorized'):
            self.client.read('slack.slack_read_channel', {'channel_id': 'C1'}, expected_link='slack-link')
        self.slack_path.write_text(json.dumps({'token': 'xoxp-synthetic', 'team_id': 'T1', 'user_id': 'U1'}))
        self.slack.team = 'T2'
        with self.assertRaisesRegex(SourceCoverageError, 'workspace link changed'):
            self.client.read('slack.slack_read_channel', {'channel_id': 'C1'}, expected_link='slack-link')
        self.assertFalse(any('conversations.history' in r[1] for r in self.http.requests))

    def test_slack_error_mapping(self):
        for answer, message in (((429, {}, b''), 'rate_limited'), ({'ok': False, 'error': 'ratelimited'}, 'rate_limited'),
                                ({'ok': False, 'error': 'missing_scope'}, 'permission_denied'),
                                ({'ok': False, 'error': 'invalid_auth'}, 'unauthorized'),
                                ({'ok': False, 'error': 'invalid_cursor'}, 'parameter_validation_failed')):
            self.slack.error = answer
            with self.assertRaisesRegex(SourceCoverageError, message):
                self.client.read('slack.slack_read_channel', {'channel_id': 'C1'}, expected_link='slack-link')

    def test_channel_text_layout_parses_like_connector(self):
        first = self.client.read('slack.slack_read_channel', {'channel_id': 'C1', 'limit': 30, 'response_format': 'detailed'},
                                 expected_link='slack-link')
        text = first['messages']
        self.assertTrue(text.startswith('Channel: #dev-hq (C1)\n\n=== Message from Ada Lovelace <ada@example.test> (U1) at 2023-11-14 17:18:20 EST === \nMessage TS: 1700000300.000200\n'))
        self.assertIn('second <@U2|Builder>\nThread: 2 replies (latest: 2023-11-14 17:20:00 EST)\nReactions: heart (1)', text)
        self.assertIn('Builder <botuser-T1-B9@slack-bots.com> (U2)', text)
        self.assertIn('Files: plot.png (ID: F1, image/png, 207.0 KB)', text)
        keys = [key for key, _ in slack_blocks(text) if isinstance(key, tuple)]
        self.assertEqual(keys, [('', '1700000300.000200'), ('', '1700000200.000100')])
        self.assertEqual(next_slack(first), 'page2')
        second = self.client.read('slack.slack_read_channel', {'channel_id': 'C1', 'cursor': 'page2'}, expected_link='slack-link')
        self.assertIn('=== Message from  (B7) at', second['messages'])
        self.assertIn('Attachment: Pull request opened\n<https://example.test/pr|Fix>', second['messages'])
        self.assertIsNone(next_slack(second))
        self.assertIn('no more messages', second['pagination_info'].lower())

    def test_thread_layout(self):
        data = self.client.read('slack.slack_read_thread', {'channel_id': 'C1', 'message_ts': '1700000300.000200'}, expected_link='slack-link')
        blocks = slack_blocks(data['messages'])
        self.assertEqual([key for key, _ in blocks], [('', '1700000300.000200'), ('', '1700000400.000100')])
        self.assertTrue(data['messages'].startswith('=== THREAD PARENT MESSAGE ===\nFrom: Ada Lovelace <ada@example.test> (U1)\n'))
        self.assertIn('=== THREAD REPLIES (1 total) ===\n\n--- Reply 1 of 1 ---\nFrom: Builder', data['messages'])
        self.assertIsNone(next_slack(data))

    def test_search_filters_types_and_window_and_paginates(self):
        args = {'channel_types': 'im,mpim', 'content_types': 'messages', 'after': '1700000000', 'before': '1700000400',
                'filters': 'is:dm', 'keywords': [], 'natural_language_query': '', 'sort': 'timestamp', 'sort_dir': 'desc',
                'limit': 20, 'include_bots': True, 'response_format': 'detailed', 'include_context': True}
        data = self.client.read('slack.slack_search_public_and_private', args, expected_link='slack-link')
        self.assertEqual(self.slack.last_query.split().count('is:dm'), 1)
        self.assertIn('after:2023-11-12', self.slack.last_query)
        self.assertIn('### Result 1 of 3\nChannel: DM (ID: D1)\nParticipants: Builder (ID: U2), Ada Lovelace (ID: U1)\n'
                      'From: Ada Lovelace <ada@example.test> (ID: U1) \nTime: ', data['results'])
        self.assertIn('Channel: DM (ID: D9)\nParticipants: Ada Lovelace (ID: U1), Ada Lovelace (ID: U1)\n', data['results'])
        self.assertNotIn('outside window', data['results'])
        self.assertNotIn('reply in channel', data['results'])
        self.assertNotIn('Attachment', data['results'])
        self.assertEqual([key for key, _ in slack_blocks(data['results']) if isinstance(key, tuple)],
                         [('D1', '1700000350.000100'), ('D1', '1700000355.000100'), ('D9', '1700000365.000100')])
        cursor = next_slack(data)
        self.assertEqual(base64.b64decode(cursor), b'CURRENT_PAGE:2')
        page2 = self.client.read('slack.slack_search_public_and_private', {**args, 'cursor': cursor}, expected_link='slack-link')
        self.assertIsNotNone(next_slack(page2))
        self.slack.search_pages = 2
        page2 = self.client.read('slack.slack_search_public_and_private', {**args, 'cursor': cursor}, expected_link='slack-link')
        self.assertTrue(page2['pagination_info'].startswith('End of results'))
        self.assertIsNone(next_slack(page2))
        with self.assertRaisesRegex(SourceCoverageError, 'page_limit_exceeded'):
            self.client.read('slack.slack_search_public_and_private',
                             {**args, 'cursor': base64.b64encode(b'CURRENT_PAGE:101').decode()}, expected_link='slack-link')
        with self.assertRaisesRegex(SourceCoverageError, 'parameter_validation_failed'):
            self.client.read('slack.slack_search_public_and_private', {**args, 'filters': ''}, expected_link='slack-link')
        self.client.read('slack.slack_search_public_and_private',
                         {**args, 'channel_types': 'public_channel', 'filters': 'is:dm x'}, expected_link='slack-link')
        self.assertIn('-is:dm', self.slack.last_query.split())
        self.assertNotIn('is:dm', self.slack.last_query.split())

    def test_search_context_from_conversation_neighbours(self):
        data = self.client.read('slack.slack_search_public_and_private', {
            'channel_types': 'im,mpim', 'after': '1700000000', 'before': '1700000400', 'filters': 'is:dm'}, expected_link='slack-link')
        first = data['results'].split('### Result 2')[0]
        self.assertIn('Context before: \n- From: Builder <botuser-T1-B9@slack-bots.com> (ID: U2) \n  Message_ts: 1700000330.000100\n'
                      '  much earlier & more\n- From: Builder <botuser-T1-B9@slack-bots.com> (ID: U2) \n  Message_ts: 1700000340.000100\n  earlier\n'
                      'Context after: \n- [See result above] From: Builder <botuser-T1-B9@slack-bots.com> (ID: U2) Message_ts: 1700000355.000100\n', first)
        self.assertNotIn('parent', first)
        self.assertNotIn('hours later', data['results'])
        self.assertEqual([call[0] for call in self.slack.context_calls], ['conversations.history', 'conversations.history'])
        keys = [key for key, _ in slack_blocks(data['results']) if isinstance(key, tuple)]
        self.assertEqual(keys, [('D1', '1700000350.000100'), ('D1', '1700000355.000100'), ('D9', '1700000365.000100')])
        concise = self.client.read('slack.slack_search_public_and_private', {
            'channel_types': 'im', 'after': '1700000000', 'before': '1700000400', 'filters': 'x',
            'response_format': 'concise'}, expected_link='slack-link')
        self.assertNotIn('Context', concise['results'])

    def test_search_context_failure_keeps_results(self):
        self.slack.context_error = {'ok': False, 'error': 'ratelimited'}
        data = self.client.read('slack.slack_search_public_and_private', {
            'channel_types': 'im', 'after': '1700000000', 'before': '1700000400', 'filters': 'x'}, expected_link='slack-link')
        self.assertIn('dm hello', data['results'])
        self.assertNotIn('Context', data['results'])
        self.assertEqual(data['context_omitted'], 3)

    def test_channel_search_thread_context_reply_count_and_permalink(self):
        self.slack.threads[('C5', '1700000300.000200')][0]['ts'] = '1700000300.000200'
        data = self.client.read('slack.slack_search_public_and_private', {
            'channel_types': 'public_channel,private_channel', 'after': '1700000000', 'before': '1700000400',
            'filters': 'after:2023-11-13', 'include_bots': True, 'sort': 'timestamp'}, expected_link='slack-link')
        self.assertIn('Channel: #general (ID: C5)', data['results'])
        self.assertIn('p1700000360000100?thread_ts=1700000300.000200&cid=C5)', data['results'])
        self.assertIn('Context before: \n- From: Ada Lovelace <ada@example.test> (ID: U1) \n  Message_ts: 1700000300.000200\n  root\n'
                      'Context after: \n- From: Ada Lovelace <ada@example.test> (ID: U1) \n  Message_ts: 1700000370.000100\n  second reply', data['results'])
        self.assertIn('From: Builder <botuser-T1-B9@slack-bots.com> (ID: U2)  [BOT]', data['results'])
        self.assertEqual(self.slack.context_calls, [('conversations.replies', 'C5', '1700000300.000200')])
        excluded = self.client.read('slack.slack_search_public_and_private', {
            'channel_types': 'private_channel', 'after': '1700000000', 'before': '1700000400', 'filters': 'x'}, expected_link='slack-link')
        self.assertIn('(0 results)', excluded['results'])

    def test_reply_count_line_for_thread_parent_hits(self):
        self.slack.context['D1'][3].update(reply_count=2, thread_ts='1700000350.000100')
        self.slack.threads[('D1', '1700000350.000100')] = [dict(self.slack.context['D1'][3]),
                                                           {'ts': '1700000351.000100', 'user': 'U2', 'text': 'r', 'thread_ts': '1700000350.000100'}]
        self.slack.match_extra['1700000350.000100'] = {'thread_ts': '1700000350.000100'}
        data = self.client.read('slack.slack_search_public_and_private', {
            'channel_types': 'im', 'after': '1700000000', 'before': '1700000400', 'filters': 'x'}, expected_link='slack-link')
        self.assertIn('Message_ts: 1700000350.000100\nReply count: 2\nPermalink: ', data['results'])
        self.assertIn('Context after: \n- From: Builder <botuser-T1-B9@slack-bots.com> (ID: U2) \n  Message_ts: 1700000351.000100', data['results'])

    def test_attachment_rendering_matches_connector(self):
        long_text = 'x' * 1200
        self.slack.history_pages[None] = ([
            {'ts': '1700000300.000200', 'user': 'U1', 'text': 'see <https://a.test|a> &amp; b', 'attachments': [
                {'from_url': 'https://a.test', 'title': 'link preview'},
                {'is_app_unfurl': True, 'app_unfurl_url': 'https://repo.test', 'text': 'repo summary'},
                {'is_app_unfurl': True, 'from_url': 'https://other.test', 'text': 'no app url'}]},
            {'ts': '1700000200.000100', 'bot_id': 'B7', 'text': '', 'attachments': [
                {'pretext': 'PR opened', 'title': '#1 Fix', 'title_link': 'https://gh.test/1?a=1&amp;b=2',
                 'fields': [{'title': 'Comments', 'value': '1'}], 'footer': 'repo'},
                {'pretext': 'commits', 'text': long_text},
                {'fallback': '[no preview available]', 'blocks': [{'type': 'table', 'rows': [
                    [{'type': 'rich_text', 'elements': [{'type': 'rich_text_section', 'elements': [{'type': 'text', 'text': 'Sprint', 'style': {'bold': True}}]}]},
                     {'type': 'raw_text', 'text': 'Owed'}],
                    [{'type': 'raw_text', 'text': '19'}, None]]}]}]}], None)
        text = self.client.read('slack.slack_read_channel', {'channel_id': 'C1'}, expected_link='slack-link')['messages']
        self.assertIn('see <https://a.test|a> & b\nApp notification from App (https://repo.test): repo summary\n\n', text)
        self.assertNotIn('link preview', text)
        self.assertNotIn('no app url', text)
        self.assertIn('Attachment: PR opened\n<https://gh.test/1?a=1&amp;b=2|#1 Fix>\nComments: 1\nrepo\n', text)
        self.assertIn('Attachment: commits\n' + 'x' * (1000 - len('commits\n')) + '...\n', text)
        self.assertTrue(text.endswith('Attachment:\n\n| *Sprint* | Owed |\n| --- | --- |\n| 19 |  |'))


class EndToEndTests(DirectTestCase):
    def setUp(self):
        super().setUp()
        self.slack = FakeSlack(self.http)

        def messages(query, path):
            if path.endswith('/messages'):
                return {'messages': [{'id': 'm1'}]}
            return {'id': 'm1', 'threadId': 't1', 'labelIds': ['INBOX'], 'internalDate': '1700000000000',
                    'payload': {'headers': [{'name': 'From', 'value': 'A <a@example.test>'}, {'name': 'Subject', 'value': 'Plan'}]}}
        self.http.routes['/gmail/v1/users/me/messages'] = messages
        self.http.routes['/gmail/v1/users/me/threads/'] = lambda q, p: {'id': 't1', 'messages': [
            {'id': 'm1', 'threadId': 't1', 'labelIds': ['INBOX'],
             'payload': {'mimeType': 'text/plain', 'headers': [{'name': 'Subject', 'value': 'Plan'}],
                         'body': {'data': b64('ship friday')}}}]}

        def files(query, path):
            if path == '/drive/v3/files':
                return {'files': [{'id': 'doc1234567890', 'name': 'Doc', 'mimeType': 'application/vnd.google-apps.document',
                                   'modifiedTime': '2023-11-14T22:00:00Z', 'webViewLink': 'https://docs.google.com/document/d/doc1234567890/edit'}]}
            if path.endswith('/export'):
                return 200, {}, b'document body'
            return {'id': 'doc1234567890', 'name': 'Doc', 'mimeType': 'application/vnd.google-apps.document'}
        self.http.routes['/drive/v3/files'] = files

    def collect(self, kind, **extra):
        config = {'kind': kind, 'include_content': True, 'link_id': 'slack-link' if kind.startswith('slack') else 'g',
                  'account_email': ACCOUNT, 'continuous_since': 1700000000, 'historical_window': [1700000000, 1700000500], **extra}
        return ConnectedSource('source', 'work', config, self.client).poll(None).events[0].payload

    def test_gmail_and_drive(self):
        mail = self.collect('gmail', query='in:anywhere')
        self.assertEqual(mail['messages'][0]['from_'], 'A a@example.test')
        self.assertEqual(mail['threads'][0]['messages'][0]['text'], 'ship friday')
        drive = self.collect('drive', all_file_types=True)
        self.assertEqual(drive['documents'][0]['text'], 'document body')

    def test_slack_channel_dms_and_search(self):
        channel = self.collect('slack', channel_id='C1')
        self.assertIn('Message TS: 1700000300.000200', channel['messages']['text'])
        self.assertIn('from a bot', channel['messages']['text'])
        self.assertTrue(channel['window_complete'])
        self.assertIn('reply text', channel['threads'][0]['text'])
        dms = self.collect('slack_dms', started_at=1700000000)
        self.assertIn('dm hello', dms['messages']['text'])
        search = self.collect('slack_search', started_at=1700000000, filters='')
        self.assertIn('reply in channel', search['messages']['text'])
        self.assertEqual((search['threads'][0]['channel_id'], search['threads'][0]['thread_ts']), ('C5', '1700000300.000200'))

    def test_calendar_poll(self):
        self.http.routes['/calendar/v3/users/me/calendarList'] = lambda q, p: {'items': [{'id': ACCOUNT, 'primary': True, 'summary': ACCOUNT}]}
        self.http.routes['/calendar/v3/calendars/'] = lambda q, p: {'items': [{'id': 'e1', 'summary': 'Standup', 'start': {'dateTime': '2026-11-18T09:00:00-05:00'}}]}
        source = CalendarSource('cal', 'work', {'link_id': 'link-cal', 'primary_calendar_id': ACCOUNT}, self.client)
        batch = source.poll(None)
        self.assertEqual([event.payload['event_id'] for event in batch.events], ['e1'])
        self.assertEqual(source.poll(batch.cursor).events, ())


class WiringTests(unittest.TestCase):
    def config(self, **extra):
        return {'scope': 'work', 'sources': [
            {'id': 'mail', 'kind': 'gmail', 'link_id': 'l1', 'account_email': ACCOUNT},
            {'id': 'cal', 'kind': 'calendar', 'link_id': 'l2', 'primary_calendar_id': ACCOUNT},
            {'id': 'dev', 'kind': 'slack', 'link_id': 'l3', 'channel_id': 'C1', 'channel_name': 'dev', 'slack_team_id': 'T1'},
            {'id': 'user', 'kind': 'native_user', 'thread_id': 't', 'project': '/tmp'}], **extra}

    def test_default_transport_unchanged(self):
        sources = sources_from_config(self.config())
        self.assertTrue(all(isinstance(source.client, NativeApps) for source in sources))

    def test_direct_transport_maps_links_and_keeps_native_user(self):
        sources = {source.source_id: source for source in sources_from_config(self.config(connector_transport='direct'))}
        client = sources['mail'].client
        self.assertIsInstance(client, DirectConnectors)
        self.assertIs(sources['cal'].client, client)
        self.assertEqual(client.accounts, {'l1': ACCOUNT, 'l2': ACCOUNT})
        self.assertEqual(client.slack_team_ids, {'l3': 'T1'})
        self.assertIsInstance(sources['user'].client, NativeApps)
        with self.assertRaises(ValueError):
            sources_from_config(self.config(connector_transport='other'))

    def test_source_can_keep_native_transport(self):
        config = self.config(connector_transport='direct')
        for item in config['sources']:
            if item['id'] == 'mail':
                item['connector_transport'] = 'native'
        sources = {source.source_id: source for source in sources_from_config(config)}
        self.assertIsInstance(sources['mail'].client, NativeApps)
        self.assertIsInstance(sources['cal'].client, DirectConnectors)
        config['sources'][0]['connector_transport'] = 'bogus'
        with self.assertRaises(ValueError):
            sources_from_config(config)

    def test_service_config_accepts_transport(self):
        from team_runtime.cli import load_service_config
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            base = {'db': 'a.sqlite3', 'socket': 'a.sock', 'scope': 'work', 'poll_seconds': 1, 'role_seconds': 1,
                    'provider_timeout': 1, 'sources': [{'kind': 'git', 'id': 'g', 'path': '.'}]}
            path.write_text(json.dumps({**base, 'connector_transport': 'direct'}))
            self.assertEqual(load_service_config(path)['connector_transport'], 'direct')
            path.write_text(json.dumps({**base, 'connector_transport': 'codex'}))
            with self.assertRaises(ValueError):
                load_service_config(path)


if __name__ == '__main__':
    unittest.main()
