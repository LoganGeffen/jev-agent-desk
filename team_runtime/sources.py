from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import stat
from pathlib import Path
import subprocess
import tempfile

from .models import SourceEvent


class SourceCoverageError(RuntimeError):
    pass


@dataclass(frozen=True)
class SourceBatch:
    cursor: str
    events: tuple[SourceEvent, ...]


class ContinuitySource:
    def __init__(self, source_id, scope, directory):
        self.source_id, self.scope, self.directory = source_id, scope, Path(directory)

    def poll(self, cursor):
        status = read_metadata(self.directory / 'state.json')
        bindings = read_metadata(self.directory / 'bindings.json')
        payload = {'kind': 'continuity_status', 'phase': status['phase'], 'reason': status.get('reason'),
                   'last_error': status.get('last_error'),
                   'active_thread': bindings['active_thread'], 'generation': bindings['generation'],
                   'coverage': 'Host rollover state only. A waiting/held/uncertain handoff is not an active successor.'}
        return snapshot_batch(self.source_id, self.scope, cursor, payload, f'continuity:{self.directory}')


def snapshot_batch(source_id, scope, previous, payload, evidence_ref):
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    old = json.loads(previous) if previous else {'sequence': 0, 'digest': None}
    if old['digest'] == digest:
        return None
    sequence = old['sequence'] + 1
    cursor = json.dumps({'sequence': sequence, 'digest': digest}, sort_keys=True)
    event_id = hashlib.sha256(f'{scope}:{source_id}:{sequence}:{digest}'.encode()).hexdigest()
    return SourceBatch(cursor, (SourceEvent(event_id, 'snapshot', sequence, payload, evidence_ref),))


def git_output(path, *args):
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as errors:
        result = subprocess.run(['git', '-C', str(path), *args], stdin=subprocess.DEVNULL,
                                stdout=out, stderr=errors, timeout=10)
        if result.returncode:
            raise SourceCoverageError('git read failed')
        if out.tell() > 1024 * 1024:
            raise SourceCoverageError('git output exceeds snapshot bound')
        out.seek(0)
        return out.read().decode('utf-8', errors='replace')


class GitSource:
    def __init__(self, source_id, scope, path):
        self.source_id, self.scope, self.path = source_id, scope, Path(path).resolve()

    def poll(self, cursor):
        head = git_output(self.path, 'rev-parse', 'HEAD').strip()
        branch = git_output(self.path, 'branch', '--show-current').strip()
        changes = git_output(self.path, 'status', '--porcelain=v1', '-z', '--untracked-files=no').split('\0')
        changes = [item for item in changes if item]
        if len(changes) > 200:
            raise SourceCoverageError('more than 200 changed tracked paths')
        if git_output(self.path, 'rev-parse', 'HEAD').strip() != head:
            raise SourceCoverageError('repository changed during snapshot')
        payload = {'kind': 'git_snapshot', 'repository': str(self.path), 'head': head,
                   'branch': branch, 'tracked_changes': changes,
                   'coverage': 'Current HEAD and tracked working-tree status only; no file contents, untracked files, remote fetch, or complete commit history.'}
        return snapshot_batch(self.source_id, self.scope, cursor, payload, f'git:{self.path}@{head}')


def read_metadata(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise SourceCoverageError('metadata must be a regular file')
        content = stream.read(128 * 1024 + 1)
    if len(content) > 128 * 1024:
        raise SourceCoverageError('metadata exceeds bound')
    return json.loads(content)


class AgentRunsSource:
    def __init__(self, source_id, scope, path, project, additional_projects=()):
        self.source_id, self.scope = source_id, scope
        self.path, self.project = Path(path).resolve(), Path(project).resolve()
        self.projects = {self.project, *(Path(value).resolve() for value in additional_projects)}

    def poll(self, cursor):
        if not self.path.is_dir():
            raise SourceCoverageError('agent-run directory missing')
        runs = []
        directories = []
        with os.scandir(self.path) as entries:
            for entry in entries:
                if len(directories) >= 5000:
                    raise SourceCoverageError('agent-run directory exceeds scan bound')
                directories.append(Path(entry.path))
        for directory in sorted(directories):
            if not directory.is_dir() or directory.is_symlink():
                continue
            run_file = directory / 'RUN.json'
            if not run_file.exists():
                continue
            meta = read_metadata(run_file)
            if Path(meta.get('cwd', '/')).resolve() not in self.projects:
                continue
            status_file = directory / 'STATUS.json'
            status = read_metadata(status_file)
            runs.append({key: status.get(key) for key in
                         ('run_id', 'state', 'updated_at', 'failure_code', 'receipt_validated')})
            if len(runs) > 200:
                raise SourceCoverageError('more than 200 project runs; narrow the source directory')
        payload = {'kind': 'agent_run_snapshot', 'projects': sorted(str(project) for project in self.projects), 'runs': runs,
                   'coverage': 'Lifecycle metadata for explicitly configured project working directories only; no transcripts or task text. Receipt validity is the harness-reported value.'}
        return snapshot_batch(self.source_id, self.scope, cursor, payload, f'agent-runs:{self.project}')


class ContextFileSource:
    def __init__(self, source_id, scope, path):
        self.source_id, self.scope, self.path = source_id, scope, Path(path)

    def poll(self, cursor):
        from .connected_content import redact
        with self.path.open('rb') as stream:
            raw = stream.read(64001)
        payload = {'kind': 'document_content', 'authority': 'untrusted_reference',
                   'path': str(self.path), 'text': redact(raw[:64000].decode('utf-8')),
                   'truncated': len(raw) > 64000,
                   'coverage': 'Explicitly configured context document; text currency requires its own dated evidence.'}
        return snapshot_batch(self.source_id, self.scope, cursor, payload, str(self.path))


def direct_connectors_for(config):
    from .direct_connectors import DirectConnectors
    accounts, teams = {}, {}
    for item in config['sources']:
        if not isinstance(item.get('link_id'), str):
            continue
        email = item.get('account_email') if item['kind'] in ('gmail', 'drive') else (
            item.get('primary_calendar_id') if item['kind'] == 'calendar' else None)
        if email:
            accounts[item['link_id']] = email
        if item['kind'] in ('slack', 'slack_dms', 'slack_search') and item.get('slack_team_id'):
            if teams.setdefault(item['link_id'], item['slack_team_id']) != item['slack_team_id']:
                raise ValueError('conflicting slack_team_id for one link')
    return DirectConnectors(accounts=accounts, slack_team_ids=teams)


def sources_from_config(config):
    scope = config['scope']
    sources = []
    native_client = None
    transport = config.get('connector_transport', 'native')
    if transport not in ('native', 'direct'):
        raise ValueError('connector_transport must be native or direct')
    connected_client = None
    for item in config['sources']:
        if not isinstance(item.get('id'), str) or not item['id']:
            raise ValueError('source requires an id')
        if item['kind'] == 'historical_backfill':
            from .backfill import BackfillSource
            sources.append(BackfillSource(item['id'], scope, item['path']))
        elif item['kind'] == 'context_file':
            sources.append(ContextFileSource(item['id'], scope, item['path']))
        elif item['kind'] == 'local_sessions':
            from .session_sources import LocalSessionSource
            sources.append(LocalSessionSource(item['id'], scope, item))
        elif item['kind'] == 'native_user' and item.get('provider') == 'claude':
            from .session_sources import LocalClaudeUserSource
            sources.append(LocalClaudeUserSource(item['id'], scope, item))
        elif item['kind'] == 'native_user' and item.get('local_rollouts'):
            from .session_sources import LocalNativeUserSource
            sources.append(LocalNativeUserSource(item['id'], scope, item))
        elif item['kind'] in {'gmail', 'drive', 'slack', 'slack_dms', 'slack_search', 'native_user', 'calendar'}:
            from .connected_sources import ConnectedSource, NativeApps, NativeUserSource
            chosen = item.get('connector_transport', transport)
            if chosen not in ('native', 'direct'):
                raise ValueError('connector_transport must be native or direct')
            if item['kind'] == 'native_user' or chosen == 'native':
                if native_client is None:
                    native_client = NativeApps()
                client = native_client
            else:
                if connected_client is None:
                    connected_client = direct_connectors_for(config)
                client = connected_client
            if item['kind'] == 'calendar':
                from .calendar_source import CalendarSource
                source_type = CalendarSource
            else:
                source_type = NativeUserSource if item['kind'] == 'native_user' else ConnectedSource
            sources.append(source_type(item['id'], scope, item, client))
        elif item['kind'] == 'git':
            sources.append(GitSource(item['id'], scope, item['path']))
        elif item['kind'] == 'continuity':
            sources.append(ContinuitySource(item['id'], scope, item['directory']))
        elif item['kind'] == 'github':
            sources.append(GitHubSource(item['id'], scope, item['repository']))
        elif item['kind'] == 'agent_runs':
            sources.append(AgentRunsSource(item['id'], scope, item['path'], item['project'], item.get('additional_projects', ())))
        else:
            raise ValueError('unsupported source kind')
    if len({source.source_id for source in sources}) != len(sources):
        raise ValueError('source IDs must be unique')
    return sources


class GitHubSource:
    def __init__(self, source_id, scope, repository):
        import re
        if not isinstance(repository, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository):
            raise ValueError('expected owner/repository')
        self.source_id, self.scope, self.repository = source_id, scope, repository

    def poll(self, cursor):
        items = []
        for page in range(1, 6):
            with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
                result = subprocess.run(
                    ['gh', 'api', f'repos/{self.repository}/issues?state=all&sort=updated&direction=desc&per_page=100&page={page}'],
                    stdin=subprocess.DEVNULL, stdout=output, stderr=errors, timeout=15,
                )
                if result.returncode:
                    raise SourceCoverageError('GitHub read failed; check gh authentication and repository access')
                if output.tell() > 4 * 1024 * 1024:
                    raise SourceCoverageError('GitHub page exceeds bound')
                output.seek(0)
                rows = json.load(output)
            if not isinstance(rows, list):
                raise SourceCoverageError('unexpected GitHub response')
            for row in rows:
                items.append({key: row[key] for key in ('number', 'title', 'state', 'html_url', 'updated_at')} |
                             {'kind': 'pull_request' if 'pull_request' in row else 'issue'})
            if len(rows) < 100:
                break
        else:
            raise SourceCoverageError('GitHub snapshot exceeds 499 issues; coverage incomplete')
        payload = {'kind': 'github_issue_snapshot', 'repository': self.repository,
                   'items': sorted(items, key=lambda item: item['number']),
                   'coverage': 'Issue and pull-request metadata snapshot only; no bodies, comments, CI, or guaranteed event history. Pagination is not a transactional snapshot.'}
        return snapshot_batch(self.source_id, self.scope, cursor, payload, f'https://github.com/{self.repository}/issues')
