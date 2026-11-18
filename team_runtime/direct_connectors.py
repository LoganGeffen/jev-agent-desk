"""First-party Google and Slack reads that answer the connector read tools.

Responses mirror the field names and Slack text layout returned by the Codex
connector so connected_content and calendar_source consume either transport.
"""
from __future__ import annotations

import base64
import csv
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import getaddresses, parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from .connected_sources import READ_TOOLS
from .sources import SourceCoverageError

GOOGLE_CREDENTIALS = Path.home() / '.google_workspace_mcp' / 'credentials'
SLACK_TOKEN = Path.home() / '.config' / 'jev' / 'slack-user-token.json'
GMAIL = 'https://gmail.googleapis.com/gmail/v1/users/me/'
DRIVE = 'https://www.googleapis.com/drive/v3/'
CALENDAR = 'https://www.googleapis.com/calendar/v3/'
SHEETS = 'https://sheets.googleapis.com/v4/spreadsheets/'
SLACK = 'https://slack.com/api/'
RESPONSE_LIMIT = 16 * 1024 * 1024
CONTENT_LIMIT = 8 * 1024 * 1024
IDENTITY_TTL = 600
FOLDER = 'application/vnd.google-apps.folder'
EXPORTS = {'application/vnd.google-apps.document': 'text/plain',
           'application/vnd.google-apps.spreadsheet': 'text/csv',
           'application/vnd.google-apps.presentation': 'text/plain'}
TEXT_TYPES = {'application/json', 'application/xml', 'application/javascript', 'application/x-yaml',
              'application/yaml', 'application/csv', 'application/x-sh', 'application/sql',
              'application/x-python', 'application/x-tex', 'application/rtf'}
CONTEXT_BEFORE, CONTEXT_AFTER = 10, 10
CONTEXT_SPAN = 2 * 3600
CONTEXT_GROUPS = 8
CONTEXT_FETCH = 200
SLACK_UNAUTHORIZED = {'invalid_auth', 'not_authed', 'token_revoked', 'token_expired', 'account_inactive',
                      'no_permission', 'two_factor_setup_required'}
SLACK_DENIED = {'missing_scope', 'not_in_channel', 'channel_not_found', 'access_denied', 'is_archived',
                'not_allowed_token_type', 'team_access_not_granted', 'thread_not_found'}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def urllib_transport(method, url, headers, body, timeout):
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read(RESPONSE_LIMIT + 1)
    except urllib.error.HTTPError as error:
        with error:
            return error.code, dict(error.headers or {}), error.read(RESPONSE_LIMIT + 1)
    except (urllib.error.URLError, TimeoutError, OSError):
        raise SourceCoverageError('connected source network error') from None


def _decode(data, headers=()):
    raw = base64.urlsafe_b64decode(data + '=' * (-len(data) % 4))
    content_type = next((h['value'] for h in headers if h.get('name', '').lower() == 'content-type'), '')
    charset = re.search(r'charset="?([A-Za-z0-9_.:-]+)', content_type)
    try:
        return raw.decode(charset[1] if charset else 'utf-8', 'replace')
    except LookupError:
        return raw.decode('utf-8', 'replace')


class _Markdown(HTMLParser):
    """Approximates html2text defaults, which the connector applies to event descriptions."""

    BLOCKS = {'p', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'table', 'tr'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.links, self.lists, self.space = [], [], [], False

    def emit(self, text):
        self.out.append(text)

    def paragraph(self):
        tail = ''.join(self.out[-3:])
        if self.out and not tail.endswith('\n\n'):
            self.emit('\n' if tail.endswith('\n') else '\n\n')
        self.space = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag in self.BLOCKS or tag in ('ul', 'ol'):
            self.paragraph()
            if tag in ('ul', 'ol'):
                self.lists.append([tag, 0])
        elif tag == 'br':
            self.emit('  \n')
            self.space = False
        elif tag == 'li':
            if not ''.join(self.out[-1:]).endswith('\n'):
                self.emit('\n')
            kind = self.lists[-1] if self.lists else ['ul', 0]
            kind[1] += 1
            self.emit('  ' * len(self.lists[1:]) + ('  * ' if kind[0] == 'ul' else f'  {kind[1]}. '))
            self.space = False
        elif tag in ('b', 'strong'):
            self.emit('**')
        elif tag in ('i', 'em'):
            self.emit('_')
        elif tag == 'a' and attributes.get('href'):
            self.links.append((attributes['href'], len(self.out)))

    def handle_endtag(self, tag):
        if tag in self.BLOCKS:
            self.paragraph()
        elif tag in ('ul', 'ol'):
            if self.lists:
                self.lists.pop()
            self.paragraph()
        elif tag in ('b', 'strong'):
            self.emit('**')
        elif tag in ('i', 'em'):
            self.emit('_')
        elif tag == 'a' and self.links:
            href, start = self.links.pop()
            text = ''.join(self.out[start:])
            del self.out[start:]
            self.emit(f'<{href}>' if text.strip() == href else f'[{text}]({href})')

    def handle_data(self, data):
        if not data:
            return
        text = re.sub(r'\s+', ' ', data)
        at_line_start = not self.out or ''.join(self.out[-1:]).endswith('\n')
        if at_line_start:
            text = text.lstrip(' ')
        elif self.space and text.startswith(' '):
            text = text[1:]
        text = re.sub(r'^(\s*)(-)(?=\s|-)', r'\1\\\2', text) if at_line_start else text
        text = re.sub(r'^(\s*\d+)(\.)(?=\s)', r'\1\\\2', text) if at_line_start else text
        text = re.sub(r'^(\s*)(\+)(?=\s)', r'\1\\\2', text) if at_line_start else text
        if text:
            self.emit(text)
            self.space = text.endswith(' ')


def _skip_wrap(paragraph):
    if paragraph[:4] == '    ' or paragraph[:1] == '\t':
        return True
    stripped = paragraph.lstrip()
    if stripped[:2] == '--' and len(stripped) > 2 and stripped[2] != '-':
        return False
    if stripped[:1] in ('-', '*') and stripped[:2] != '**':
        return True
    if re.search(r' \| ', paragraph):
        return True
    return bool(re.match(r'\d+\.\s', stripped) or re.match(r'[-\*\+]\s', stripped))


def html_markdown(html, width=78):
    parser = _Markdown()
    parser.feed(html)
    parser.close()
    parser.paragraph()
    text = ''.join(parser.out) or '\n\n'
    result, newlines = '', 0
    for paragraph in text.split('\n'):
        if paragraph:
            if not _skip_wrap(paragraph):
                indent = '    ' if paragraph.startswith('  * ') else ''
                result += '\n'.join(textwrap.wrap(paragraph, width, break_long_words=False, subsequent_indent=indent))
                if paragraph.endswith('  '):
                    result += '  \n'
                    newlines = 1
                elif indent:
                    result += '\n'
                    newlines = 1
                else:
                    result += '\n\n'
                    newlines = 2
            elif not re.fullmatch(r'\s+', paragraph):
                result += paragraph + '\n'
                newlines = 1
        elif newlines < 2:
            result += '\n'
            newlines += 1
    return result


def _rich(element):
    if not isinstance(element, dict):
        return ''
    if element.get('type') in ('text', 'raw_text'):
        text = element.get('text', '')
        style = element.get('style') or {}
        for flag, mark in (('code', '`'), ('italic', '_'), ('strike', '~'), ('bold', '*')):
            if style.get(flag) and text:
                text = mark + text + mark
        return text
    if element.get('type') == 'link':
        return element.get('text') or element.get('url', '')
    if element.get('type') == 'user':
        return f"<@{element.get('user_id', '')}>"
    return ''.join(_rich(child) for child in element.get('elements') or [])


def _table(block):
    rows = ['| ' + ' | '.join(_rich(cell).replace('\n', ' ') for cell in row) + ' |' for row in block.get('rows') or []]
    if rows:
        rows.insert(1, '| ' + ' | '.join(['---'] * len(block['rows'][0])) + ' |')
    return '\n'.join(rows)


def _header_text(value):
    if '=?' not in value:
        return value
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _clamp(value, default, low, high):
    try:
        number = int(value if value is not None else default)
    except (TypeError, ValueError):
        raise SourceCoverageError('connected source parameter_validation_failed') from None
    return max(low, min(number, high))


class DirectConnectors:
    def __init__(self, timeout=30, *, credential_dir=GOOGLE_CREDENTIALS, slack_token_path=SLACK_TOKEN,
                 accounts=None, slack_team_ids=None, transport=None, clock=time.time,
                 slack_timezone='America/New_York'):
        self.timeout = timeout
        self.credential_dir = Path(credential_dir)
        self.slack_token_path = Path(slack_token_path)
        self.accounts = dict(accounts or {})
        self.slack_team_ids = dict(slack_team_ids or {})
        self.transport = transport or urllib_transport
        self.clock = clock
        self.slack_zone = ZoneInfo(slack_timezone)
        self.close()

    def start(self):
        pass

    def close(self):
        self._tokens = {}
        self._verified = {}
        self._slack = None
        self._users = {}
        self._channels = {}
        self._member_cache = {}

    def read(self, tool, arguments, *, expected_email=None, expected_link=None):
        if tool not in READ_TOOLS:
            raise ValueError('tool is outside the read allowlist')
        if not isinstance(arguments, dict):
            raise SourceCoverageError('connected source parameter_validation_failed')
        try:
            service, name = tool.split('.', 1)
            if service == 'slack':
                self._slack_identity(expected_link)
                data = getattr(self, '_slack_' + name)(arguments)
            else:
                email = expected_email or self.accounts.get(arguments.get('link_id'))
                if not isinstance(email, str) or not re.fullmatch(r'[^/\\\s@]+@[^/\\\s@]+', email):
                    raise SourceCoverageError('connected account identity required')
                self._google_identity(service, email)
                data = getattr(self, '_' + tool.replace('.', '_'))(email, arguments)
            if not isinstance(data, dict):
                raise SourceCoverageError('connected response must be an object')
            return data
        except SourceCoverageError as error:
            if re.search(r'unauthorized|identity|link changed|credential', str(error)):
                self.close()
            raise
        except BaseException:
            self.close()
            raise

    # Google

    def _google_token(self, email):
        cached = self._tokens.get(email)
        if cached and cached[1] > self.clock() + 60:
            return cached[0]
        try:
            credentials = json.loads((self.credential_dir / (email + '.json')).read_text())
        except FileNotFoundError:
            raise SourceCoverageError('connected source unauthorized') from None
        except (OSError, ValueError):
            raise SourceCoverageError('connected source credential unreadable') from None
        if not isinstance(credentials, dict) or not all(isinstance(credentials.get(key), str) and credentials[key]
                                                         for key in ('client_id', 'client_secret', 'refresh_token')):
            raise SourceCoverageError('connected source unauthorized')
        token_uri = credentials.get('token_uri') or 'https://oauth2.googleapis.com/token'
        if not token_uri.startswith('https://'):
            raise SourceCoverageError('connected source credential unreadable')
        body = urllib.parse.urlencode({'grant_type': 'refresh_token', 'client_id': credentials['client_id'],
                                       'client_secret': credentials['client_secret'],
                                       'refresh_token': credentials['refresh_token']}).encode()
        status, _, data = self.transport('POST', token_uri, {'Content-Type': 'application/x-www-form-urlencoded'},
                                         body, self.timeout)
        if status in (400, 401):
            raise SourceCoverageError('connected source unauthorized')
        if status != 200:
            raise SourceCoverageError('connected source token refresh failed')
        try:
            payload = json.loads(data)
            token = payload['access_token']
            lifetime = int(payload.get('expires_in', 3600))
        except (ValueError, KeyError, TypeError):
            raise SourceCoverageError('connected source token refresh failed') from None
        self._tokens[email] = (token, self.clock() + lifetime)
        return token

    def _google(self, email, url, params=None, *, raw=False, missing_ok=False):
        if params:
            url += '?' + urllib.parse.urlencode(params, doseq=True)
        for attempt in (0, 1):
            headers = {'Authorization': 'Bearer ' + self._google_token(email), 'Accept': '*/*' if raw else 'application/json'}
            status, response_headers, data = self.transport('GET', url, headers, None, self.timeout)
            if status == 401 and attempt == 0:
                self._tokens.pop(email, None)
                continue
            break
        if len(data) > RESPONSE_LIMIT:
            raise SourceCoverageError('connected response exceeds bound')
        if status == 200:
            if raw:
                return data
            try:
                return json.loads(data)
            except ValueError:
                raise SourceCoverageError('unsupported connected response') from None
        if status == 404 and missing_ok:
            return None
        reason = ''
        try:
            error = json.loads(data).get('error', {})
            reason = ' '.join(str(item.get('reason', '')) for item in error.get('errors', [])) + ' ' + str(error.get('status', ''))
        except (ValueError, AttributeError):
            pass
        if status == 429 or (status == 403 and re.search(r'rateLimit|userRateLimit|RESOURCE_EXHAUSTED', reason)):
            raise SourceCoverageError('connected source rate_limited; retry later')
        if status == 401:
            raise SourceCoverageError('connected source unauthorized')
        if status == 403:
            raise SourceCoverageError('connected source permission_denied')
        if status == 404:
            raise SourceCoverageError('connected source not_found')
        if status == 400:
            raise SourceCoverageError('connected source parameter_validation_failed')
        raise SourceCoverageError('connected source read failed')

    def _google_identity(self, service, email):
        key = (service, email.lower())
        if self._verified.get(key, 0) > self.clock():
            return
        if service == 'gmail':
            actual = self._google(email, GMAIL + 'profile').get('emailAddress')
        elif service == 'google_drive':
            actual = self._google(email, DRIVE + 'about', {'fields': 'user(emailAddress)'}).get('user', {}).get('emailAddress')
        elif service == 'google_calendar':
            actual = self._google(email, CALENDAR + 'calendars/primary').get('id')
        else:
            raise ValueError('unsupported connected service')
        if not isinstance(actual, str) or actual.lower() != email.lower():
            raise SourceCoverageError('connected account identity changed')
        self._verified[key] = self.clock() + IDENTITY_TTL

    def _gmail_get_profile(self, email, arguments):
        profile = self._google(email, GMAIL + 'profile')
        return {'email': profile.get('emailAddress'), 'messages_total': profile.get('messagesTotal'),
                'threads_total': profile.get('threadsTotal'), 'history_id': profile.get('historyId')}

    def _gmail_search_emails(self, email, arguments):
        query = arguments.get('query') or ''
        if not isinstance(query, str):
            raise SourceCoverageError('connected source parameter_validation_failed')
        limit = _clamp(arguments.get('max_results'), 10, 1, 100)
        params = {'q': query, 'maxResults': limit}
        if arguments.get('next_page_token'):
            params['pageToken'] = arguments['next_page_token']
        if arguments.get('label_ids'):
            params['labelIds'] = list(arguments['label_ids'])
        if re.search(r'\bin:(anywhere|spam|trash)\b', query, re.I):
            params['includeSpamTrash'] = 'true'
        listing = self._google(email, GMAIL + 'messages', params)
        emails = []
        for item in listing.get('messages', [])[:limit]:
            message = self._google(email, GMAIL + 'messages/' + urllib.parse.quote(item['id'], safe=''),
                                   {'format': 'metadata', 'metadataHeaders': ['From', 'To', 'Cc', 'Subject', 'Date']},
                                   missing_ok=True)
            if message is not None:
                emails.append(self._email_row(email, message))
        return {'emails': emails, 'next_page_token': listing.get('nextPageToken')}

    @staticmethod
    def _email_row(account, message):
        headers = {}
        for header in message.get('payload', {}).get('headers', []):
            headers.setdefault(header['name'].lower(), _header_text(header['value']))
        try:
            moment = parsedate_to_datetime(headers['date'])
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
        except (KeyError, TypeError, ValueError, IndexError):
            moment = datetime.fromtimestamp(int(message.get('internalDate', 0)) / 1000, timezone.utc)
        subject = headers.get('subject', '')
        return {'id': message['id'], 'thread_id': message.get('threadId'),
                'from_': re.sub(r'[<>]', '', headers.get('from', '')).strip(),
                'to': [address for _, address in getaddresses([headers.get('to', '')]) if address],
                'cc': [address for _, address in getaddresses([headers.get('cc', '')]) if address],
                'subject': subject, 'snippet': message.get('snippet'), 'labels': message.get('labelIds', []),
                'email_ts': moment.isoformat(),
                'display_url': 'https://mail.google.com/mail/u/?authuser=' + urllib.parse.quote(account, safe='') + '#all/' + message['id'],
                'display_title': subject}

    def _gmail_batch_read_email_threads(self, email, arguments):
        thread_ids = arguments.get('thread_ids') or []
        if arguments.get('message_ids'):
            thread_ids = []
            for message_id in list(arguments['message_ids'])[:100]:
                found = self._google(email, GMAIL + 'messages/' + urllib.parse.quote(message_id, safe=''),
                                     {'format': 'minimal'}, missing_ok=True)
                if found and found.get('threadId'):
                    thread_ids.append(found['threadId'])
        if not isinstance(thread_ids, list) or not thread_ids:
            raise SourceCoverageError('connected source parameter_validation_failed')
        keep = _clamp(arguments.get('max_messages'), 20, 1, 100)
        responses = []
        for thread_id in list(dict.fromkeys(thread_ids))[:100]:
            thread = self._google(email, GMAIL + 'threads/' + urllib.parse.quote(thread_id, safe=''),
                                  {'format': 'full'}, missing_ok=True)
            if thread is None:
                continue
            responses.append({'id': thread['id'], 'history_id': thread.get('historyId'),
                              'messages': [self._message(item) for item in thread.get('messages', [])[-keep:]],
                              'snippet': None})
        return {'responses': responses}

    def _message(self, message):
        return {'id': message['id'], 'thread_id': message.get('threadId'), 'label_ids': message.get('labelIds', []),
                'snippet': message.get('snippet'), 'history_id': message.get('historyId'),
                'internal_date': message.get('internalDate'), 'payload': self._part(message.get('payload', {})),
                'size_estimate': message.get('sizeEstimate'), 'classification_label_values': None}

    def _part(self, part):
        body = part.get('body', {})
        headers = [{'name': h.get('name', ''), 'value': _header_text(h.get('value', ''))} for h in part.get('headers', [])]
        mime = part.get('mimeType', '')
        content = _decode(body['data'], headers) if body.get('data') and mime.startswith('text/') else None
        children = part.get('parts')
        return {'part_id': part.get('partId', ''), 'mime_type': mime, 'filename': part.get('filename', ''),
                'headers': headers,
                'body': {'size': body.get('size', 0), 'base64_url_content': None, 'content': content,
                         'attachment_id': body.get('attachmentId')},
                'read_attachment_supported': None,
                'parts': [self._part(child) for child in children] if children else None}

    def _drive_row(self, item):
        row = {'url': item.get('webViewLink'), 'title': item.get('name'), 'id': item['id'],
               'mime_type': item.get('mimeType'), 'size': item.get('size'),
               'file_or_folder': 'folder' if item.get('mimeType') == FOLDER else 'file',
               'created_at': item.get('createdTime'), 'updated_at': item.get('modifiedTime'),
               'viewedByMeTime': item.get('viewedByMeTime'), 'display_title': item.get('name'),
               'display_url': item.get('webViewLink'), 'parent_ids': item.get('parents', [])}
        for source, target in (('driveId', 'drive_id'), ('shared', 'shared'), ('sharedWithMeTime', 'shared_with_me_time')):
            if source in item:
                row[target] = item[source]
        return row

    def _drive_list(self, email, clauses, size, *, order=True, page_token=None):
        params = {'q': ' and '.join(clauses), 'pageSize': size, 'corpora': 'allDrives',
                  'includeItemsFromAllDrives': 'true', 'supportsAllDrives': 'true',
                  'fields': 'nextPageToken,files(id,name,mimeType,modifiedTime,createdTime,webViewLink,size,'
                            'parents,driveId,shared,viewedByMeTime,sharedWithMeTime)'}
        if order:
            params['orderBy'] = 'modifiedTime desc'
            if not any('modifiedTime' in clause for clause in clauses):
                now = datetime.fromtimestamp(self.clock(), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                params['q'] += f" and modifiedTime <= '{now}'"

        if page_token:
            params['pageToken'] = page_token
        return self._google(email, DRIVE + 'files', params)

    def _google_drive_search(self, email, arguments):
        clauses = []
        special = arguments.get('special_filter_query_str') or ''
        if special:
            clauses.append('(' + special + ')')
        types = {'document': "mimeType = 'application/vnd.google-apps.document'",
                 'folder': "mimeType = '" + FOLDER + "'", 'image': "mimeType contains 'image/'"}
        item_type = arguments.get('item_type')
        if item_type is not None:
            if item_type not in types:
                raise SourceCoverageError('connected source parameter_validation_failed')
            clauses.append(types[item_type])
        query = arguments.get('query') or ''
        if query:
            clauses.append("fullText contains '" + query.replace('\\', '\\\\').replace("'", "\\'") + "'")
        if not clauses:
            clauses.append('trashed = false')
        listing = self._drive_list(email, clauses, _clamp(arguments.get('topn'), 20, 1, 100),
                                   order=not query, page_token=arguments.get('page_token'))
        rows = [self._drive_row(item) for item in listing.get('files', [])]
        if arguments.get('require_viewed_by_user'):
            rows = [row for row in rows if row.get('viewedByMeTime')]
        return {'results': rows, 'next_page_token': listing.get('nextPageToken')}

    def _google_drive_recent_documents(self, email, arguments):
        listing = self._drive_list(email, ['trashed = false'], _clamp(arguments.get('top_k'), 10, 1, 100))
        rows = [self._drive_row(item) for item in listing.get('files', [])]
        if arguments.get('require_viewed_by_user'):
            rows = [row for row in rows if row.get('viewedByMeTime')]
        return {'results': rows}

    def _google_drive_fetch(self, email, arguments):
        url = arguments.get('url') or ''
        match = (re.search(r'/(?:d|folders)/([A-Za-z0-9_-]{10,})', url)
                 or re.search(r'[?&]id=([A-Za-z0-9_-]{10,})', url)
                 or re.fullmatch(r'([A-Za-z0-9_-]{10,})', url))
        if not match:
            raise SourceCoverageError('connected source parameter_validation_failed')
        file_id = match[1]
        meta = self._google(email, DRIVE + 'files/' + file_id, {
            'supportsAllDrives': 'true',
            'fields': 'id,name,mimeType,size,webViewLink,modifiedTime,createdTime,parents,driveId'})
        mime = meta.get('mimeType', '')
        if mime == FOLDER:
            listing = self._drive_list(email, [f"'{file_id}' in parents", 'trashed = false'], 100)
            content = json.dumps([self._drive_row(item) for item in listing.get('files', [])], ensure_ascii=False)
        else:
            if mime == 'application/vnd.google-apps.spreadsheet':
                data = self._sheet_text(email, file_id)
            elif mime in EXPORTS:
                data = self._google(email, DRIVE + 'files/' + file_id + '/export', {'mimeType': EXPORTS[mime]}, raw=True)
            elif mime.startswith('text/') or mime in TEXT_TYPES or mime.endswith(('+json', '+xml')):
                if int(meta.get('size') or 0) > CONTENT_LIMIT:
                    raise SourceCoverageError('connected source content exceeds bound')
                data = self._google(email, DRIVE + 'files/' + file_id, {'alt': 'media', 'supportsAllDrives': 'true'}, raw=True)
            else:
                raise SourceCoverageError('connected source unsupported_content')
            if len(data) > CONTENT_LIMIT:
                raise SourceCoverageError('connected source content exceeds bound')
            content = data.decode('utf-8', 'replace')
        return {'content': content, 'title': meta.get('name'), 'url': meta.get('webViewLink'), 'id': meta['id'],
                'mime_type': 'application/json' if mime == FOLDER else 'text/plain', 'source_mime_type': mime,
                'parent_ids': meta.get('parents', []), 'drive_id': meta.get('driveId'),
                'created_time': meta.get('createdTime'), 'modified_time': meta.get('modifiedTime'),
                'is_empty': not content, 'display_url': meta.get('webViewLink'), 'display_title': meta.get('name')}

    def _sheet_text(self, email, file_id):
        """Every tab as CSV of displayed values; falls back to Drive's first-tab export."""
        try:
            book = self._google(email, SHEETS + file_id, {'fields': 'sheets.properties(title,sheetType)'})
            titles = [sheet['properties']['title'] for sheet in book.get('sheets', [])
                      if sheet['properties'].get('sheetType', 'GRID') == 'GRID']
            ranges = self._google(email, SHEETS + file_id + '/values:batchGet', {
                'ranges': ["'" + title.replace("'", "''") + "'" for title in titles],
                'valueRenderOption': 'FORMATTED_VALUE', 'majorDimension': 'ROWS'}).get('valueRanges', [])
        except SourceCoverageError as error:
            if 'permission_denied' not in str(error) and 'unauthorized' not in str(error):
                raise
            return self._google(email, DRIVE + 'files/' + file_id + '/export', {'mimeType': 'text/csv'}, raw=True)
        sections = []
        for title, values in zip(titles, ranges):
            stream = io.StringIO()
            csv.writer(stream, lineterminator='\n').writerows(values.get('values', []))
            sections.append(f'# Sheet: {title}\n' + stream.getvalue())
        return '\n\x0c'.join(sections).encode()

    def _google_calendar_list_calendars(self, email, arguments):
        params = {'maxResults': _clamp(arguments.get('max_results'), 100, 1, 250)}
        if arguments.get('next_page_token'):
            params['pageToken'] = arguments['next_page_token']
        listing = self._google(email, CALENDAR + 'users/me/calendarList', params)
        return {'calendars': [{'id': item['id'], 'summary': item.get('summaryOverride') or item.get('summary'),
                               'access_role': item.get('accessRole'), 'primary': bool(item.get('primary')),
                               'color_id': item.get('colorId'), 'background_color': item.get('backgroundColor')}
                              for item in listing.get('items', [])],
                'next_page_token': listing.get('nextPageToken')}

    def _google_calendar_search_events(self, email, arguments):
        calendar = arguments.get('calendar_id') or 'primary'
        zone_name = arguments.get('timezone_str') or 'UTC'
        try:
            zone = ZoneInfo(zone_name)
        except (ValueError, KeyError, OSError):
            raise SourceCoverageError('connected source parameter_validation_failed') from None
        params = {'singleEvents': 'true', 'orderBy': 'startTime', 'timeZone': zone_name,
                  'maxResults': _clamp(arguments.get('max_results'), 50, 1, 2500)}
        for source, target in (('time_min', 'timeMin'), ('time_max', 'timeMax')):
            value = arguments.get(source)
            if value:
                try:
                    moment = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
                except ValueError:
                    raise SourceCoverageError('connected source parameter_validation_failed') from None
                params[target] = (moment if moment.tzinfo else moment.replace(tzinfo=zone)).isoformat()
        if arguments.get('next_page_token'):
            params['pageToken'] = arguments['next_page_token']
        if arguments.get('query'):
            params['q'] = arguments['query']
        listing = self._google(email, CALENDAR + 'calendars/' + urllib.parse.quote(calendar, safe='') + '/events', params)
        return {'events': [self._event(item, zone_name) for item in listing.get('items', [])],
                'next_page_token': listing.get('nextPageToken')}

    @staticmethod
    def _event(event, zone_name):
        def when(value):
            if not value:
                return None
            return value.get('dateTime') or (value['date'] + 'T00:00:00' if value.get('date') else None)
        organizer = event.get('organizer', {})
        attendee = next((item for item in event.get('attendees', []) if item.get('self')), None)
        url = event.get('htmlLink')
        if url and 'ctz=' not in url:
            url += ('&' if '?' in url else '?') + 'ctz=' + zone_name
        attachments = event.get('attachments')
        if attachments:
            attachments = [{'file_url': item.get('fileUrl') or None, 'title': item.get('title') or None,
                            'mime_type': item.get('mimeType') or None, 'icon_link': item.get('iconLink') or None}
                           for item in attachments]
        return {'organizer': {'is_self': organizer.get('self'), 'email': organizer.get('email'),
                              'display_name': organizer.get('displayName')},
                'guests_can_modify': event.get('guestsCanModify'), 'locked': event.get('locked'),
                'id': event['id'], 'summary': event.get('summary'), 'status': event.get('status'),
                'location': event.get('location'), 'color_id': event.get('colorId'), 'event_label_id': None,
                'event_type': event.get('eventType'), 'start': when(event.get('start')), 'end': when(event.get('end')),
                'url': url, 'description': html_markdown(event.get('description') or ''),
                'my_response_status': attendee.get('responseStatus') if attendee else None,
                'transparency': event.get('transparency', 'opaque'), 'visibility': event.get('visibility'),
                'attachments': attachments or None, 'recurring_event_id': event.get('recurringEventId'),
                'original_start_time': when(event.get('originalStartTime')),
                'display_url': url, 'display_title': event.get('summary')}

    # Slack

    def _slack_call(self, method, params):
        token = self._slack_token()['token']
        url = SLACK + method + '?' + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        status, _, data = self.transport('GET', url, {'Authorization': 'Bearer ' + token}, None, self.timeout)
        if status == 429:
            raise SourceCoverageError('connected source rate_limited; retry later')
        if status in (401, 403):
            raise SourceCoverageError('connected source unauthorized')
        if status != 200:
            raise SourceCoverageError('connected source read failed')
        if len(data) > RESPONSE_LIMIT:
            raise SourceCoverageError('connected response exceeds bound')
        try:
            payload = json.loads(data)
        except ValueError:
            raise SourceCoverageError('unsupported connected response') from None
        if not payload.get('ok'):
            error = str(payload.get('error', ''))
            if error == 'ratelimited':
                raise SourceCoverageError('connected source rate_limited; retry later')
            if error in SLACK_UNAUTHORIZED:
                raise SourceCoverageError('connected source unauthorized')
            if error in SLACK_DENIED:
                raise SourceCoverageError('connected source permission_denied')
            if error.startswith('invalid_') or error in ('page_limit_exceeded',):
                raise SourceCoverageError('connected source ' + ('page_limit_exceeded' if error == 'page_limit_exceeded'
                                                                 else 'parameter_validation_failed'))
            raise SourceCoverageError('connected source read failed')
        return payload

    def _slack_token(self):
        if self._slack is None:
            try:
                stored = json.loads(self.slack_token_path.read_text())
            except FileNotFoundError:
                raise SourceCoverageError('connected source unauthorized') from None
            except (OSError, ValueError):
                raise SourceCoverageError('connected source credential unreadable') from None
            if not isinstance(stored, dict) or not all(isinstance(stored.get(key), str) and stored[key]
                                                       for key in ('token', 'team_id', 'user_id')):
                raise SourceCoverageError('connected source unauthorized')
            self._slack = {key: stored[key] for key in ('token', 'team_id', 'user_id')}
        return self._slack

    def _slack_identity(self, expected_link):
        stored = self._slack_token()
        expected_team = self.slack_team_ids.get(expected_link) or stored['team_id']
        if self._verified.get(('slack', expected_team), 0) > self.clock():
            return
        auth = self._slack_call('auth.test', {})
        if auth.get('team_id') != expected_team or auth.get('team_id') != stored['team_id'] or auth.get('user_id') != stored['user_id']:
            raise SourceCoverageError('connected workspace link changed')
        self._verified[('slack', expected_team)] = self.clock() + IDENTITY_TTL

    def _user(self, user_id):
        if not user_id:
            return {'name': '', 'email': '', 'bot': False}
        if user_id not in self._users:
            try:
                user = self._slack_call('users.info', {'user': user_id})['user']
            except SourceCoverageError as error:
                if 'read failed' not in str(error) and 'permission_denied' not in str(error):
                    raise
                user = {}
            profile = user.get('profile', {})
            email = profile.get('email') or ''
            if user.get('is_bot') and not email and profile.get('bot_id'):
                email = f"botuser-{user.get('team_id', self._slack_token()['team_id'])}-{profile['bot_id']}@slack-bots.com"
            self._users[user_id] = {'name': profile.get('display_name') or profile.get('real_name') or user.get('real_name')
                                    or user.get('name') or '',
                                    'email': email, 'bot': bool(user.get('is_bot'))}
        return self._users[user_id]

    def _author(self, message):
        user = message.get('user')
        if user:
            return user, self._user(user)
        bot = message.get('bot_id') or ''
        return bot, {'name': message.get('bot_profile', {}).get('name') or message.get('username') or '',
                     'email': '', 'bot': True}

    def _time(self, ts):
        return datetime.fromtimestamp(float(ts), self.slack_zone).strftime('%Y-%m-%d %H:%M:%S %Z')

    def _text(self, text):
        text = re.sub(r'<@([UW][A-Z0-9]+)>', lambda m: f'<@{m[1]}|{self._user(m[1])["name"]}>', text or '')
        return text.replace('&lt;', '<').replace('&gt;', '>').replace('&amp;', '&')

    def _extras(self, message, *, thread_info=True, attachments=True):
        lines = []
        if thread_info and message.get('reply_count') and message.get('thread_ts') == message.get('ts'):
            latest = f" (latest: {self._time(message['latest_reply'])})" if message.get('latest_reply') else ''
            lines.append(f"Thread: {message['reply_count']} replies{latest}")
        for attachment in (message.get('attachments') or []) if attachments else []:
            if attachment.get('from_url') or attachment.get('original_url') or attachment.get('is_app_unfurl'):
                continue
            title = attachment.get('title')
            if title and attachment.get('title_link'):
                title = f"<{attachment['title_link']}|{title}>"
            fields = [f"{field.get('title', '')}: {field.get('value', '')}" for field in attachment.get('fields') or []
                      if field.get('title') or field.get('value')]
            parts = [attachment.get('pretext'), title, attachment.get('text'), *fields, attachment.get('footer')]
            tables = [_table(block) for block in attachment.get('blocks') or [] if block.get('type') == 'table']
            body = '\n'.join(part for part in parts if part) or ('' if tables else attachment.get('fallback') or '')
            line = 'Attachment:' + (' ' + (body[:1000] + '...' if len(body) > 1000 else body) if body else '')
            lines.append(line + ''.join('\n\n' + table for table in tables))
        files = []
        for item in message.get('files', []) or []:
            size = float(item.get('size') or 0)
            unit = 'B'
            for unit in ('B', 'KB', 'MB', 'GB'):
                if size < 1024 or unit == 'GB':
                    break
                size /= 1024
            files.append(f"{item.get('name') or item.get('title') or ''} (ID: {item.get('id')}, {item.get('mimetype', '')}, "
                         + (f'{int(size)} B' if unit == 'B' else f'{size:.1f} {unit}') + ')')
        if files:
            lines.append('Files: ' + ', '.join(files))
        reactions = [f"{item['name']} ({item.get('count', 0)})" for item in message.get('reactions', []) or []]
        if reactions:
            lines.append('Reactions: ' + ', '.join(reactions))
        for attachment in (message.get('attachments') or []) if attachments else []:
            if attachment.get('is_app_unfurl') and attachment.get('app_unfurl_url'):
                lines.append(f"App notification from App ({attachment.get('app_unfurl_url', '')}): {attachment.get('text') or ''}")
        return '\n'.join([self._text(message.get('text'))] + lines)

    def _identity_line(self, message, label='', id_prefix=''):
        uid, user = self._author(message)
        email = f" <{user['email']}>" if user['email'] else ''
        return f"{label}{user['name']}{email} ({id_prefix}{uid})", user

    def _channel(self, channel_id):
        if channel_id not in self._channels:
            self._channels[channel_id] = self._slack_call('conversations.info', {'channel': channel_id})['channel']
        return self._channels[channel_id]

    @staticmethod
    def _next(payload):
        return payload.get('response_metadata', {}).get('next_cursor') or None

    def _slack_slack_read_channel(self, arguments):
        channel_id = arguments.get('channel_id')
        if not isinstance(channel_id, str) or not channel_id:
            raise SourceCoverageError('connected source parameter_validation_failed')
        history = self._slack_call('conversations.history', {
            'channel': channel_id, 'limit': _clamp(arguments.get('limit'), 100, 1, 100),
            'oldest': arguments.get('oldest'), 'latest': arguments.get('latest'), 'cursor': arguments.get('cursor')})
        channel = self._channel(channel_id)
        name = '#' + channel['name'] if channel.get('name') else channel_id
        blocks = []
        for message in history.get('messages', []):
            identity, _ = self._identity_line(message, '=== Message from ')
            blocks.append(f"{identity} at {self._time(message['ts'])} === \nMessage TS: {message['ts']}\n{self._extras(message)}")
        cursor = self._next(history) if history.get('has_more') else None
        result = {'messages': f'Channel: {name} ({channel_id})\n\n' + '\n\n'.join(blocks),
                  'pagination_info': (f'There are more messages available. To view the next page, use cursor: `{cursor}`\n'
                                      if cursor else 'There are no more messages available.\n')}
        if cursor:
            result['next_cursor'] = cursor
        return result

    def _slack_slack_read_thread(self, arguments):
        channel_id, thread_ts = arguments.get('channel_id'), arguments.get('message_ts')
        if not channel_id or not isinstance(thread_ts, str) or not re.fullmatch(r'\d+\.\d+', thread_ts):
            raise SourceCoverageError('connected source parameter_validation_failed')
        replies = self._slack_call('conversations.replies', {
            'channel': channel_id, 'ts': thread_ts, 'limit': _clamp(arguments.get('limit'), 100, 1, 1000),
            'oldest': arguments.get('oldest'), 'latest': arguments.get('latest'), 'cursor': arguments.get('cursor')})
        messages = replies.get('messages', [])
        parts = []

        def render(message):
            identity, _ = self._identity_line(message, 'From: ')
            return f"{identity}\nTime: {self._time(message['ts'])}\nMessage TS: {message['ts']}\n{self._extras(message, thread_info=False)}"
        parent = messages[0] if messages and messages[0].get('ts') == thread_ts else None
        if parent:
            parts.append('=== THREAD PARENT MESSAGE ===\n' + render(parent))
            messages = messages[1:]
        if messages:
            total = (parent or {}).get('reply_count') or len(messages)
            parts.append(f'=== THREAD REPLIES ({total} total) ===')
            parts.extend(f'--- Reply {index} of {total} ---\n' + render(message)
                         for index, message in enumerate(messages, 1))
        else:
            parts.append('No thread messsages')
        cursor = self._next(replies) if replies.get('has_more') else None
        result = {'messages': '\n\n'.join(parts) + '\n',
                  'pagination_info': (f'There are more messages in this thread. To view the next page, use cursor: `{cursor}`\n'
                                      if cursor else 'There are no more messages in this thread.\n')}
        if cursor:
            result['next_cursor'] = cursor
        return result

    def _members(self, channel_id):
        if channel_id not in self._member_cache:
            members = self._slack_call('conversations.members', {'channel': channel_id, 'limit': 50}).get('members', [])
            self._member_cache[channel_id] = members
        return self._member_cache[channel_id]

    @staticmethod
    def _thread_of(match):
        if match.get('thread_ts'):
            return match['thread_ts']
        found = re.search(r'[?&]thread_ts=(\d+\.\d+)', match.get('permalink') or '')
        return found[1] if found else None

    def _search_context(self, matches):
        """Neighbouring messages per hit, one history or replies read per conversation.

        search.messages does not return previous/next, so neighbours come from the
        conversation, matching the connector: a thread hit (parent or reply) gets the
        other messages of its thread; a top-level hit gets channel messages that are
        not thread parents. Up to ten each side, within two hours of the hit.
        """
        groups = {}
        for match in matches:
            channel = match.get('channel', {}).get('id')
            if channel and re.fullmatch(r'\d+\.\d+', str(match.get('ts', ''))):
                groups.setdefault((channel, self._thread_of(match)), []).append(match['ts'])
        context, omitted, reply_counts = {}, 0, {}
        for index, ((channel, thread), stamps) in enumerate(groups.items()):
            if index >= CONTEXT_GROUPS:
                omitted += len(stamps)
                continue
            params = {'channel': channel, 'limit': CONTEXT_FETCH, 'inclusive': 'true',
                      'oldest': f'{min(map(float, stamps)) - CONTEXT_SPAN:.6f}',
                      'latest': f'{max(map(float, stamps)) + CONTEXT_SPAN:.6f}'}
            try:
                if thread:
                    found = self._slack_call('conversations.replies', {**params, 'ts': thread})
                else:
                    found = self._slack_call('conversations.history', params)
            except SourceCoverageError as error:
                if not re.search(r'rate_limited|permission_denied|read failed', str(error)):
                    raise
                omitted += len(stamps)
                continue
            rows = sorted((item for item in found.get('messages', []) if re.fullmatch(r'\d+\.\d+', str(item.get('ts', '')))
                           and (thread or item['ts'] in stamps or not item.get('reply_count'))), key=lambda item: float(item['ts']))
            oldest_seen = float(rows[0]['ts']) if rows and found.get('has_more') else None
            positions = {item['ts']: position for position, item in enumerate(rows)}
            reply_counts.update({(channel, item['ts']): item['reply_count'] for item in rows if item.get('reply_count')})
            for stamp in stamps:
                position = positions.get(stamp)
                if position is None:
                    continue
                before = [item for item in rows[max(0, position - CONTEXT_BEFORE):position]
                          if float(stamp) - float(item['ts']) <= CONTEXT_SPAN]
                if oldest_seen is not None and position < CONTEXT_BEFORE and float(stamp) - oldest_seen < CONTEXT_SPAN:
                    omitted += 1
                after = [item for item in rows[position + 1:position + 1 + CONTEXT_AFTER]
                         if float(item['ts']) - float(stamp) <= CONTEXT_SPAN]
                sections = [(title, items) for title, items in (('Context before: ', before), ('Context after: ', after)) if items]
                if sections:
                    context[(channel, stamp)] = sections
        return context, omitted, reply_counts

    def _slack_slack_search_public_and_private(self, arguments):
        types = {item.strip() for item in (arguments.get('channel_types') or 'public_channel,private_channel,mpim,im').split(',') if item.strip()}
        if not types <= {'public_channel', 'private_channel', 'mpim', 'im'}:
            raise SourceCoverageError('connected source parameter_validation_failed')
        if 'messages' not in (arguments.get('content_types') or 'messages'):
            raise SourceCoverageError('connected source parameter_validation_failed')
        keywords = arguments.get('keywords') or []
        filters = arguments.get('filters') or ''
        if not isinstance(keywords, list) or not isinstance(filters, str):
            raise SourceCoverageError('connected source parameter_validation_failed')
        if not keywords and not filters.strip() and not (arguments.get('natural_language_query') or '').strip():
            raise SourceCoverageError('connected source parameter_validation_failed')
        terms = [str(item) for item in keywords] + [token for token in filters.split() if token.lower() not in ('is:dm', '-is:dm')]
        if types <= {'im', 'mpim'}:
            terms.append('is:dm')
        elif types <= {'public_channel', 'private_channel'}:
            terms.append('-is:dm')
        lower = upper = None
        if arguments.get('after') not in (None, ''):
            lower = float(arguments['after'])
            terms.append('after:' + (datetime.fromtimestamp(lower, timezone.utc) - timedelta(days=2)).strftime('%Y-%m-%d'))
        if arguments.get('before') not in (None, ''):
            upper = float(arguments['before'])
            terms.append('before:' + (datetime.fromtimestamp(upper, timezone.utc) + timedelta(days=2)).strftime('%Y-%m-%d'))
        if not [term for term in terms if term not in ('is:dm', '-is:dm')]:
            raise SourceCoverageError('connected source parameter_validation_failed')
        page = 1
        if arguments.get('cursor'):
            try:
                page = int(base64.b64decode(arguments['cursor']).decode().removeprefix('CURRENT_PAGE:'))
            except (ValueError, UnicodeDecodeError):
                raise SourceCoverageError('connected source parameter_validation_failed') from None
        if page > 100:
            raise SourceCoverageError('connected source page_limit_exceeded')
        sort = 'timestamp' if arguments.get('sort') == 'timestamp' else 'score'
        search = self._slack_call('search.messages', {
            'query': ' '.join(terms), 'count': _clamp(arguments.get('limit'), 20, 1, 20), 'page': page,
            'sort': sort, 'sort_dir': 'asc' if arguments.get('sort_dir') == 'asc' else 'desc', 'highlight': 'false'})
        messages = search.get('messages', {})
        matches = []
        for match in messages.get('matches', []):
            channel = match.get('channel', {})
            kind = ('im' if channel.get('is_im') else 'mpim' if channel.get('is_mpim')
                    else 'private_channel' if channel.get('is_private') or channel.get('is_group') else 'public_channel')
            stamp = float(match.get('ts', 0))
            if kind not in types or (lower is not None and stamp < lower) or (upper is not None and stamp > upper):
                continue
            if not arguments.get('include_bots') and (match.get('bot_id') or match.get('subtype') == 'bot_message'):
                continue
            matches.append((kind, match))
        detailed = arguments.get('response_format', 'detailed') != 'concise'
        context_length = _clamp(arguments.get('max_context_length'), 2000, 1, 20000)
        shown = {match.get('ts') for _, match in matches}
        context, omitted, reply_counts = {}, 0, {}
        if detailed and arguments.get('include_context', True):
            context, omitted, reply_counts = self._search_context([match for _, match in matches])
        blocks = []
        for index, (kind, match) in enumerate(matches, 1):
            channel = match.get('channel', {})
            label = {'im': 'DM', 'mpim': 'Group DM'}.get(kind) or '#' + str(channel.get('name', ''))
            lines = [f'### Result {index} of {len(matches)}', f"Channel: {label} (ID: {channel.get('id')})"]
            if kind in ('im', 'mpim'):
                members = self._members(channel['id'])
                if kind == 'im':
                    me = self._slack_token()['user_id']
                    members = [next((uid for uid in members if uid != me), me), me]
                lines.append('Participants: ' + ', '.join(f"{self._user(uid)['name']} (ID: {uid})" for uid in members))
            identity, user = self._identity_line(match, 'From: ', 'ID: ')
            lines.append(identity + ' ' + (' [BOT]' if user['bot'] else ''))
            lines += [f"Time: {self._time(match['ts'])}", f"Message_ts: {match['ts']}"]
            replies = match.get('reply_count') or reply_counts.get((channel.get('id'), match['ts']))
            if replies:
                lines.append(f'Reply count: {replies}')
            permalink = match.get('permalink', '')
            if 'thread_ts=' in permalink and 'cid=' not in permalink and channel.get('id'):
                permalink += '&cid=' + channel['id']
            lines += [f"Permalink: [link]({permalink})", 'Text: ', self._extras(match, thread_info=False, attachments=False)]
            for title, entries in context.get((channel.get('id'), match['ts']), ()):
                lines.append(title)
                for item in entries:
                    identity, _ = self._identity_line(item, 'From: ', 'ID: ')
                    if item['ts'] in shown:
                        lines.append(f"- [See result above] {identity} Message_ts: {item['ts']}")
                    else:
                        lines.append(f"- {identity} \n  Message_ts: {item['ts']}\n  {self._text(item.get('text'))[:context_length]}")
            blocks.append('\n'.join(lines) + '\n\n---\n\n')
        query = arguments.get('natural_language_query') or ''
        text = f'# Search Results for: {query}\n\n## Messages ({len(matches)} results)\n' + ''.join(blocks)
        paging = messages.get('paging', {})
        more = page < int(paging.get('pages') or 0)
        result = {'results': text}
        if omitted:
            result['context_omitted'] = omitted
        if more:
            cursor = base64.b64encode(f'CURRENT_PAGE:{page + 1}'.encode()).decode()
            result['pagination_info'] = f'For the next page of results use cursor `{cursor}`\n'
            result['next_cursor'] = cursor
        else:
            result['pagination_info'] = 'End of results - No more pages available.\n'
        return result
