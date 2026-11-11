from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
import tempfile
import uuid

from .models import SourceEvent


class WorkerUnavailable(RuntimeError):
    pass


def _process_identity(pid):
    value = Path(f'/proc/{pid}/stat').read_text()
    return value[value.rfind(')') + 2:].split()[19]


class StreamWorkerGateway:
    """Own persistent Claude streams; never adopt a process by resuming its history."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.workers = {}
        self.lock = threading.RLock()
        with runtime._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS assistant_worker_deliveries (
                operation_id TEXT PRIMARY KEY, worker_id TEXT NOT NULL, digest TEXT NOT NULL,
                state TEXT NOT NULL, created_at REAL NOT NULL)''')

    def launch(self, scope, cwd, *, executable, model, system_prompt, tools=()):
        session = str(uuid.uuid4())
        command = [str(executable), '--safe-mode', '--strict-mcp-config', '--mcp-config',
                   '{"mcpServers":{}}', '--setting-sources', '', '--settings',
                   '{"disableAllHooks":true}', '--disable-slash-commands', '--no-chrome',
                   '-p', '--input-format', 'stream-json', '--output-format', 'stream-json',
                   '--verbose', '--replay-user-messages', '--model', model, '--effort', 'low',
                   '--permission-mode', 'dontAsk', '--permission-prompts', 'none',
                   '--system-prompt', system_prompt, '--tools', ','.join(tools), '--session-id', session]
        if tools:
            command += ['--allowedTools', ','.join(tools)]
        return self._launch(scope, cwd, command, session)

    def _launch(self, scope, cwd, command, session):
        cwd = str(Path(cwd).resolve(strict=True))
        env = {k: v for k, v in os.environ.items()
               if k not in {'CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT'}}
        stderr = tempfile.TemporaryFile(mode='w+t')
        process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=stderr,
                                   text=True, start_new_session=True, bufsize=1)
        worker_id = str(uuid.uuid4())
        binding = {'target_id': 'owned-worker:' + worker_id, 'worker_id': worker_id, 'scope': scope, 'provider': 'claude-stream',
                   'session_id': session, 'pid': process.pid,
                   'start_ticks': _process_identity(process.pid), 'generation': 1, 'cwd': cwd}
        item = {'binding': binding, 'process': process, 'sequence': 0, 'status': 'starting',
                'error': None, 'model': None, 'stderr': stderr, 'pending': []}
        with self.lock:
            self.workers[binding['worker_id']] = item
        thread = threading.Thread(target=self._read, args=(item,), daemon=True)
        item['reader'] = thread
        thread.start()
        return dict(binding)

    def _owned(self, binding):
        item = self.workers.get(binding.get('worker_id'))
        if item is None or item['binding'] != binding:
            raise WorkerUnavailable('Exact live worker binding unavailable; history resume is not attachment')
        process = item['process']
        try:
            live = process.poll() is None and _process_identity(process.pid) == binding['start_ticks']
        except OSError:
            live = False
        if not live:
            raise WorkerUnavailable('Owned worker process is no longer live')
        return item

    def inspect(self, binding):
        with self.lock:
            item = self._owned(binding)
            return {'binding': dict(binding), 'status': 'live', 'activity': item['status'], 'model': item['model'],
                    'cursor': str(item['sequence']), 'error': item['error'], 'same_live_process': True}

    def submit(self, binding, text, operation_id):
        if not isinstance(text, str) or not text.strip() or len(text) > 100_000:
            raise ValueError('Worker text must be nonempty and bounded')
        if not isinstance(operation_id, str) or not operation_id:
            raise ValueError('operation_id required')
        digest = hashlib.sha256(text.encode()).hexdigest()
        with self.lock:
            item = self._owned(binding)
            with self.runtime._transaction() as db:
                old = db.execute('SELECT * FROM assistant_worker_deliveries WHERE operation_id=?',
                                 (operation_id,)).fetchone()
                if old:
                    if old['worker_id'] != binding['worker_id'] or old['digest'] != digest:
                        raise ValueError('Operation identity reused with different worker or text')
                    return {'status': 'uncertain' if old['state'] == 'sending' else old['state'],
                            'operation_id': operation_id, 'replayed': True}
                db.execute('INSERT INTO assistant_worker_deliveries VALUES (?,?,?,?,?)',
                           (operation_id, binding['worker_id'], digest, 'sending', time.time()))
            item['pending'].append(operation_id)
            payload = {'uuid': str(uuid.uuid5(uuid.NAMESPACE_URL, operation_id)), 'type': 'user', 'message': {'role': 'user', 'content': text},
                       'parent_tool_use_id': None, 'session_id': binding['session_id']}
            status = 'submitted'
            try:
                item['process'].stdin.write(json.dumps(payload) + '\n')
                item['process'].stdin.flush()
            except (BrokenPipeError, OSError):
                status = 'uncertain'
            with self.runtime._transaction() as db:
                db.execute('UPDATE assistant_worker_deliveries SET state=? WHERE operation_id=?',
                           (status, operation_id))
            item['status'] = 'working' if status == 'submitted' else 'uncertain'
            return {'status': status, 'operation_id': operation_id, 'replayed': False}

    def _append(self, item, payload):
        binding = item['binding']
        with self.lock:
            previous = str(item['sequence']) if item['sequence'] else None
            cursor = str(item['sequence'] + 1)
            source = 'worker:' + binding['worker_id']
            event_id = source + ':' + cursor
            self.runtime.accept_batch(binding['scope'], source, previous, cursor,
                [SourceEvent(event_id, cursor, 1,
                    {'kind': 'assistant_worker_event', 'binding': binding,
                     'in_reply_to': item['pending'][0] if len(item['pending']) == 1 else None,
                     'correlation': 'single_pending_input' if len(item['pending']) == 1 else 'unknown',
                     **payload}, event_id)])
            item['sequence'] += 1

    def _read(self, item):
        process = item['process']
        try:
            for line in iter(lambda: process.stdout.readline(2_000_001), ''):
                if len(line) > 2_000_000:
                    raise ValueError('Worker event exceeds bound')
                event = json.loads(line)
                session = event.get('session_id')
                if session and session != item['binding']['session_id']:
                    raise WorkerUnavailable('Worker stream session identity changed')
                kind = event.get('type')
                if kind == 'system' and event.get('subtype') == 'init':
                    item['model'] = event.get('model')
                    item['status'] = 'working' if item['pending'] else 'ready'
                    self._append(item, {'type': 'ready', 'model': item['model']})
                elif kind in ('assistant', 'user'):
                    message = event.get('message', {})
                    content = message.get('content', [])
                    content = [{'type': 'text', 'text': content}] if isinstance(content, str) else content
                    text = '\n'.join(p['text'] for p in content if p.get('type') == 'text')
                    tools = [p.get('name') for p in content if p.get('type') == 'tool_use']
                    if text or tools:
                        self._append(item, {'type': kind, 'text': text, 'tools': tools,
                                            'model': message.get('model')})
                elif kind == 'result':
                    item['status'] = 'failed' if event.get('is_error') else 'ready'
                    self._append(item, {'type': 'result', 'text': event.get('result', ''),
                                        'status': 'failed' if event.get('is_error') else 'completed'})
                    with self.lock:
                        item['pending'].clear()
        except Exception as error:
            item['error'] = type(error).__name__
            item['status'] = 'uncertain'
            self._append(item, {'type': 'coverage_gap', 'error': type(error).__name__})
        finally:
            process.stdout.close()
            if item['status'] != 'uncertain':
                item['status'] = 'disconnected'

    def poll(self, binding, cursor=None):
        number = int(cursor or 0)
        if number < 0:
            raise ValueError('Invalid cursor')
        source = 'worker:' + binding['worker_id']
        with self.runtime.lock:
            rows = self.runtime.connection.execute(
                '''SELECT payload,evidence_ref,item_id FROM source_events
                   WHERE scope=? AND source_id=? AND CAST(item_id AS INTEGER)>?
                   ORDER BY CAST(item_id AS INTEGER) LIMIT 100''',
                (binding['scope'], source, number)).fetchall()
        events = []
        for row in rows:
            payload = json.loads(row['payload'])
            events.append({'id': row['evidence_ref'], 'kind': ('blocked' if payload.get('status') == 'failed' else
                                    {'assistant': 'progress', 'user': 'progress', 'ready': 'progress',
                                     'coverage_gap': 'blocked'}.get(payload['type'], payload['type'])),
                           'text': payload.get('text', ''), 'evidence_ref': row['evidence_ref'],
                           'in_reply_to': payload.get('in_reply_to'), 'payload': payload})
        if any(event['payload']['binding'] != binding for event in events):
            raise WorkerUnavailable('Persisted worker identity changed')
        try:
            live = self.inspect(binding)
        except WorkerUnavailable as error:
            live = {'status': 'gone', 'same_live_process': False, 'error': str(error)}
        return {**live, 'status': 'ok' if live['same_live_process'] else live['status'], 'events': events, 'cursor': rows[-1]['item_id'] if rows else str(number)}

    def close(self, binding):
        with self.lock:
            item = self._owned(binding)
            process = item['process']
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=4)
        process.stdin.close()
        item['reader'].join(timeout=2)
        item['stderr'].close()
