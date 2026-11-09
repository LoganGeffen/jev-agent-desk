from __future__ import annotations

import hashlib
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import tempfile
import time
import tomllib

from .models import SourceEvent, UserPrincipal
from .sources import SourceBatch, SourceCoverageError, snapshot_batch, read_metadata


READ_TOOLS = {'gmail.get_profile', 'gmail.search_emails', 'google_drive.recent_documents', 'slack.slack_read_channel', 'slack.slack_search_public_and_private', 'google_drive.search', 'google_drive.fetch', 'gmail.batch_read_email_threads', 'slack.slack_read_thread'}
READ_TOOLS |= {'google_calendar.list_calendars', 'google_calendar.search_events'}


class NativeApps:
    def __init__(self, timeout=45):
        self.timeout = timeout
        self.process = None
        self.temporary = None
        self.errors = None
        self.pending = b''
        self.number = 0
        self.catalog = {}

    def close(self):
        if self.process is not None:
            if self.process.poll() is None:
                os.killpg(self.process.pid, signal.SIGTERM)
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(self.process.pid, signal.SIGKILL)
                    self.process.wait()
            self.process.stdin.close()
            self.process.stdout.close()
            self.process = None
        if self.errors is not None:
            self.errors.close()
            self.errors = None
        if self.temporary is not None:
            self.temporary.cleanup()
            self.temporary = None
        self.pending = b''
        self.catalog = {}

    def start(self):
        if self.process is not None and self.process.poll() is None:
            self.errors.seek(0)
            self.errors.truncate()
            return
        self.close()
        self.temporary = tempfile.TemporaryDirectory(prefix='team-connected-')
        self.errors = tempfile.TemporaryFile()
        settings = {'features.apps': True, 'features.plugins': False, 'features.hooks': False,
                    'features.shell_tool': False, 'features.unified_exec': False,
                    'features.multi_agent': False, 'features.multi_agent_v2': False,
                    'features.skill_search': False, 'features.skip_host_skill_discovery': True,
                    'features.shell_snapshot': False, 'web_search': 'disabled',
                    'project_doc_max_bytes': 0, 'notify': []}
        config = Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))) / 'config.toml'
        if config.exists():
            for name in tomllib.loads(config.read_text()).get('mcp_servers', {}):
                if not re.fullmatch(r'[A-Za-z0-9_-]+', name):
                    raise SourceCoverageError('unsupported configured MCP name')
                settings[f'mcp_servers.{name}.enabled'] = False
        command = ['codex', 'app-server', '--stdio']
        for key, value in settings.items():
            command += ['-c', key + '=' + json.dumps(value)]
        environment = {key: value for key, value in os.environ.items()
                       if key not in {'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'TYPESAFE_API_KEY', 'ELEVENLABS_API_KEY'}}
        try:
            self.process = subprocess.Popen(command, cwd=self.temporary.name, env=environment,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=self.errors, start_new_session=True)
            self.rpc('initialize', {'clientInfo': {'name': 'persistent_team_sources', 'version': '1'},
                                    'capabilities': {'experimentalApi': True}})
            self.send({'method': 'initialized'})
            self.thread = self.rpc('thread/start', {'cwd': self.temporary.name, 'ephemeral': True,
                                   'environments': [], 'sandbox': 'read-only', 'approvalPolicy': 'never'})['thread']['id']
            result = self.rpc('mcpServerStatus/list', {'threadId': self.thread, 'serverName': 'codex_apps', 'detail': 'toolsAndAuthOnly'})
            self.catalog = next((server['tools'] for server in result.get('data', []) if server['name'] == 'codex_apps'), {})
        except BaseException:
            self.close()
            raise

    def send(self, message):
        self.process.stdin.write((json.dumps(message) + '\n').encode())
        self.process.stdin.flush()

    def rpc(self, method, params):
        self.number += 1
        identifier = self.number
        self.send({'id': identifier, 'method': method, 'params': params})
        deadline = time.monotonic() + self.timeout
        while True:
            if time.monotonic() >= deadline:
                raise SourceCoverageError('native connection timed out')
            while b'\n' not in self.pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                    raise SourceCoverageError('native connection timed out')
                chunk = os.read(self.process.stdout.fileno(), 65536)
                if not chunk:
                    raise SourceCoverageError('native connection closed')
                self.pending += chunk
                if len(self.pending) > 8 * 1024 * 1024:
                    raise SourceCoverageError('native frame exceeds bound')
            line, self.pending = self.pending.split(b'\n', 1)
            response = json.loads(line)
            if response.get('id') == identifier and 'method' not in response:
                if 'error' in response:
                    raise SourceCoverageError('native API request failed')
                return response['result']
            if 'id' in response and 'method' in response:
                self.send({'id': response['id'], 'error': {'code': -32601, 'message': 'Background reader does not accept interactive requests'}})
                raise SourceCoverageError('native connection requires interaction')

    def read(self, tool, arguments, *, expected_email=None, expected_link=None):
        if tool not in READ_TOOLS:
            raise ValueError('tool is outside the read allowlist')
        try:
            self.start()
            metadata = self.catalog.get(tool, {})
            if metadata.get('annotations', {}).get('readOnlyHint') is not True:
                raise SourceCoverageError('connected read tool unavailable')
            meta = metadata.get('_meta', {})
            if expected_email:
                accounts = meta.get('link_accounts', [])
                if not any(account.get('link_id') == arguments.get('link_id') and
                           account.get('profile_email') == expected_email for account in accounts):
                    raise SourceCoverageError('connected account identity changed')
            if expected_link and meta.get('link_id') != expected_link:
                raise SourceCoverageError('connected workspace link changed')
            result = self.rpc('mcpServer/tool/call', {'threadId': self.thread, 'server': 'codex_apps',
                                                    'tool': tool, 'arguments': arguments})
            if result.get('isError'):
                for code in ('page_limit_exceeded', 'parameter_validation_failed', 'permission_denied', 'unauthorized'):
                    if any(code in block.get('text', '')
                           for block in result.get('content', []) if block.get('type') == 'text'):
                        raise SourceCoverageError('connected source ' + code)
                raise SourceCoverageError('connected source read failed')
            data = result.get('structuredContent')
            if data is None:
                blocks = result.get('content', [])
                if len(blocks) != 1 or blocks[0].get('type') != 'text':
                    raise SourceCoverageError('unsupported connected response')
                data = json.loads(blocks[0]['text'])
            if not isinstance(data, dict):
                raise SourceCoverageError('connected response must be an object')
            return data
        except BaseException:
            self.close()
            raise


class ConnectedSource:
    def __init__(self, source_id, scope, config, client):
        self.source_id, self.scope, self.config, self.client = source_id, scope, config, client

    def close(self):
        self.client.close()

    def poll(self, cursor):
        if self.config.get('include_content'):
            from .connected_content import collect
            return collect(self, cursor)
        config = self.config
        kind = config['kind']
        if kind == 'gmail':
            query = config.get('query', 'in:inbox newer_than:7d')
            data = self.client.read('gmail.search_emails', {'link_id': config['link_id'], 'query': query, 'max_results': 20}, expected_email=config['account_email'])
            payload = {'account': config['account_email'], 'query': query,
                       'emails': [{key: row.get(key) for key in ('id', 'thread_id', 'from_', 'subject', 'email_ts', 'display_url', 'labels')} for row in data['emails']],
                       'more_available': bool(data.get('next_page_token')),
                       'coverage': 'First 20 matching messages, metadata only. No bodies, snippets, attachments, or complete history.'}
            reference = f"gmail:{config['account_email']}:{self.source_id}"
        elif kind == 'drive':
            if config.get('started_at'):
                since = datetime.fromtimestamp(config['started_at'], timezone.utc).isoformat().replace('+00:00', 'Z')
                data = self.client.read('google_drive.search', {'link_id': config['link_id'], 'topn': 20,
                    'special_filter_query_str': f"modifiedTime >= '{since}' and trashed = false",
                    'best_effort_fetch': False}, expected_email=config['account_email'])
            else:
                data = self.client.read('google_drive.recent_documents', {'link_id': config['link_id'], 'top_k': 20}, expected_email=config['account_email'])
            payload = {'account': config['account_email'],
                       'files': [{key: row.get(key) for key in ('id', 'title', 'url', 'mime_type', 'updated_at')} for row in data['results']],
                       'started_at': config.get('started_at'),
                       'possibly_more_available': len(data['results']) >= 20,
                       'coverage': 'Up to 20 matching accessible files, metadata only; no file contents, deletion feed, pagination, or complete history.'}
            reference = f"drive:{config['account_email']}:{self.source_id}"
        elif kind == 'slack_dms':
            since = int(config['started_at'])
            coarse_date = (datetime.fromtimestamp(since, timezone.utc) - timedelta(days=1)).date().isoformat()
            data = self.client.read('slack.slack_search_public_and_private', {
                'channel_types': 'im,mpim', 'content_types': 'messages', 'after': str(since),
                'filters': 'after:' + coarse_date, 'keywords': [], 'natural_language_query': '',
                'sort': 'timestamp', 'sort_dir': 'desc', 'limit': 20, 'include_bots': True,
                'response_format': 'concise', 'include_context': False}, expected_link=config['link_id'])
            messages, pagination = data['results'], data['pagination_info']
            if not isinstance(messages, str) or not isinstance(pagination, str):
                raise SourceCoverageError('unsupported Slack search format')
            payload = {'workspace_link': config['link_id'], 'started_at': since,
                       'messages': messages[:12000], 'truncated': len(messages) > 12000,
                       'content_digest': hashlib.sha256(messages.encode()).hexdigest(),
                       'more_available': not pagination.startswith('End of results - No more pages available.'),
                       'coverage': 'Latest 20 search-indexed DM/group-DM messages since activation, including bots and newly created DMs. Text limited to 12000 characters. No pagination, thread expansion, or complete archive; indexing delays and polling gaps can miss messages.'}
            reference = f"slack-dms:{config['link_id']}"
        elif kind == 'slack':
            data = self.client.read('slack.slack_read_channel', {'channel_id': config['channel_id'], 'limit': 10, 'response_format': 'concise'}, expected_link=config['link_id'])
            messages = data['messages']
            if not isinstance(messages, str):
                raise SourceCoverageError('unsupported Slack message format')
            payload = {'channel_id': config['channel_id'], 'channel_name': config['channel_name'],
                       'messages': messages[:12000], 'truncated': len(messages) > 12000,
                       'content_digest': hashlib.sha256(messages.encode()).hexdigest(),
                       'coverage': 'Latest 10 channel messages; text limited to 12000 characters. No DMs, thread replies, or complete history.'}
            reference = f"slack:{config['channel_id']}"
        else:
            raise ValueError('unsupported connected source kind')
        payload['kind'] = kind + '_snapshot'
        if len(json.dumps(payload).encode()) > 64 * 1024:
            raise SourceCoverageError('connected snapshot exceeds bound')
        return snapshot_batch(self.source_id, self.scope, cursor, payload, reference)


class NativeUserSource:
    def __init__(self, source_id, scope, config, client):
        self.source_id, self.scope, self.config, self.client = source_id, scope, config, client
        self.principal = UserPrincipal(f'local-user:{os.getuid()}', True, frozenset({scope}))

    def close(self):
        self.client.close()

    def poll(self, cursor):
        try:
            return self._poll(cursor)
        except BaseException:
            self.client.close()
            raise

    def _poll(self, cursor):
        if self.config.get('binding_path'):
            return self._poll_bindings(cursor)
        self.client.start()
        thread = self.config['thread_id']
        metadata = self.client.rpc('thread/read', {'threadId': thread})['thread']
        if metadata['id'] != thread or Path(metadata['cwd']).resolve() != Path(self.config['project']).resolve():
            raise SourceCoverageError('native thread identity changed')
        previous = json.loads(cursor) if cursor else None
        if previous and previous.get('thread_id', thread) != thread:
            raise SourceCoverageError('native cursor belongs to another thread')
        if previous is None and self.config.get('after_turn_id'):
            previous = {'anchor': self.config['after_turn_id']}
        turns, page_cursor, found = [], None, False
        for _ in range(10):
            args = {'threadId': thread, 'sortDirection': 'desc', 'limit': 20, 'itemsView': 'summary'}
            if page_cursor:
                args['cursor'] = page_cursor
            page = self.client.rpc('thread/turns/list', args)
            for turn in page['data']:
                turns.append(turn)
                if previous is None or turn['id'] == previous['anchor']:
                    found = True
                    break
            if found:
                break
            page_cursor = page.get('nextCursor')
            if not page_cursor:
                break
        if previous and not found:
            raise SourceCoverageError('native cursor anchor missing; history coverage incomplete')
        if not turns:
            return None
        latest = turns[0]
        events = []
        for turn in reversed(turns):
            for item in turn['items']:
                if item.get('type') != 'userMessage':
                    continue
                if item['id'] in self.config.get('excluded_user_item_ids', []):
                    expected = self.config.get('excluded_user_item_digests', {}).get(item['id'])
                    if expected and hashlib.sha256(json.dumps(item['content'], sort_keys=True).encode()).hexdigest() != expected:
                        raise SourceCoverageError('excluded bootstrap content changed')
                    continue
                for index, part in enumerate(item['content']):
                    if part.get('type') != 'text':
                        continue
                    text = part['text']
                    if not isinstance(text, str) or len(text.encode()) > 64 * 1024:
                        raise SourceCoverageError('native user text exceeds bound')
                    identity = f"{thread}/{turn['id']}/{item['id']}/{index}"
                    events.append(SourceEvent(hashlib.sha256(identity.encode()).hexdigest(), identity, 1,
                                              {'kind': 'native_user_text', 'text': text}, 'native-user:' + identity))
        latest_user_items = [item for item in latest['items'] if item.get('type') == 'userMessage']
        updated = json.dumps({'thread_id': thread, 'anchor': latest['id'], 'digest': hashlib.sha256(json.dumps(latest_user_items, sort_keys=True).encode()).hexdigest()}, sort_keys=True)
        if updated == cursor:
            return None
        return SourceBatch(updated, tuple(events))

    def _poll_bindings(self, cursor):
        binding = read_metadata(Path(self.config['binding_path']))
        entries = binding['entries']
        if (binding['project'] != str(Path(self.config['project']).resolve()) or
                type(binding['generation']) is not int or binding['generation'] < 0 or
                not isinstance(entries, list) or not 1 <= len(entries) <= 100 or
                len({item['thread_id'] for item in entries}) != len(entries) or
                binding['active_thread'] not in {item['thread_id'] for item in entries}):
            raise SourceCoverageError('invalid native binding')
        old = json.loads(cursor) if cursor else {}
        if old.get('generation', 0) > binding['generation']:
            raise SourceCoverageError('native binding generation regressed')
        cursors = old.get('threads', {})
        if old and 'threads' not in old:
            cursors = {self.config['thread_id']: cursor}
        updated, events = dict(cursors), []
        for item in entries:
            if item['thread_id'] != self.config['thread_id'] and (
                    not item.get('after_turn_id') or not item.get('excluded_user_item_ids') or
                    set(item.get('excluded_user_item_digests', {})) != set(item['excluded_user_item_ids'])):
                raise SourceCoverageError('successor capture floor missing')
            config = {key: value for key, value in self.config.items() if key != 'binding_path'}
            config.update({key: item[key] for key in ('thread_id', 'after_turn_id',
                'excluded_user_item_ids', 'excluded_user_item_digests') if key in item})
            child = NativeUserSource(self.source_id, self.scope, config, self.client)
            batch = child.poll(cursors.get(item['thread_id']))
            if batch is not None:
                updated[item['thread_id']] = batch.cursor
                events.extend(batch.events)
        result = json.dumps({'generation': binding['generation'], 'threads': updated}, sort_keys=True)
        return None if result == cursor else SourceBatch(result, tuple(events))
