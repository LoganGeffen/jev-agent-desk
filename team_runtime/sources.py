from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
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


class AgentRunsSource:
    def __init__(self, source_id, scope, path, project):
        self.source_id, self.scope = source_id, scope
        self.path, self.project = Path(path).resolve(), Path(project).resolve()

    def poll(self, cursor):
        if not self.path.is_dir():
            raise SourceCoverageError('agent-run directory missing')
        runs = []
        for directory in sorted(self.path.iterdir()):
            if not directory.is_dir() or directory.is_symlink():
                continue
            run_file = directory / 'RUN.json'
            if not run_file.exists():
                continue
            if run_file.stat().st_size > 128 * 1024:
                raise SourceCoverageError('run metadata exceeds bound')
            meta = json.loads(run_file.read_text())
            if Path(meta.get('cwd', '/')).resolve() != self.project:
                continue
            status_file = directory / 'STATUS.json'
            if status_file.stat().st_size > 128 * 1024:
                raise SourceCoverageError('status metadata exceeds bound')
            status = json.loads(status_file.read_text())
            runs.append({key: status.get(key) for key in
                         ('run_id', 'state', 'updated_at', 'failure_code', 'receipt_validated')})
            if len(runs) > 200:
                raise SourceCoverageError('more than 200 project runs; narrow the source directory')
        payload = {'kind': 'agent_run_snapshot', 'project': str(self.project), 'runs': runs,
                   'coverage': 'Lifecycle metadata for exact project cwd only; no transcripts or task text. Receipt validity is the harness-reported value.'}
        return snapshot_batch(self.source_id, self.scope, cursor, payload, f'agent-runs:{self.project}')


def sources_from_config(config):
    scope = config['scope']
    sources = []
    for item in config['sources']:
        if not isinstance(item.get('id'), str) or not item['id']:
            raise ValueError('source requires an id')
        if item['kind'] == 'git':
            sources.append(GitSource(item['id'], scope, item['path']))
        elif item['kind'] == 'github':
            sources.append(GitHubSource(item['id'], scope, item['repository']))
        elif item['kind'] == 'agent_runs':
            sources.append(AgentRunsSource(item['id'], scope, item['path'], item['project']))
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
