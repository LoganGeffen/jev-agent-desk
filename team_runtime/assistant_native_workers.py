from dataclasses import asdict
import hashlib
import json
import time
import uuid

from .assistant_workers import WorkerUnavailable


class NativeWorkerGateway:
    def __init__(self, runtime, backend, driver):
        self.runtime, self.backend, self.driver = runtime, backend, driver
        self.targets = {}
        self.connection_id = str(uuid.uuid4())
        with runtime._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS assistant_native_deliveries (
                operation_id TEXT PRIMARY KEY, target_id TEXT NOT NULL, digest TEXT NOT NULL,
                status TEXT NOT NULL, queue_id TEXT, created_at REAL NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS assistant_native_turns (
                thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, operation_id TEXT NOT NULL,
                PRIMARY KEY (thread_id,turn_id))''')

    def bind(self, target):
        self.driver.validate(target)
        self.backend.validate(target)
        binding = {'target_id': target.key, 'provider': 'codex-live', 'target': asdict(target),
                   'backend_identity': list(self.backend.socket_identity),
                   'connection_id': self.connection_id}
        self.targets[target.key] = (target, binding)
        return json.loads(json.dumps(binding))

    def _target(self, binding):
        entry = self.targets.get(binding.get('target_id'))
        if not entry or json.loads(json.dumps(entry[1])) != binding:
            raise WorkerUnavailable('Exact admitted native worker binding unavailable')
        if not self.backend.connected or list(self.backend.socket_identity) != binding['backend_identity']:
            raise WorkerUnavailable('Owning native backend unavailable or changed')
        self.driver.validate(entry[0])
        thread = self.backend.validate(entry[0])
        return entry[0], thread

    def inspect(self, binding):
        _, thread = self._target(binding)
        return {'status': 'live', 'binding': binding, 'activity': thread.get('status'),
                'same_live_process': True, 'detail': 'Loaded thread on its owning backend; exact pane checked'}

    def submit(self, binding, text, operation_id):
        if not isinstance(text, str) or not text.strip() or len(text) > 100_000:
            raise ValueError('Worker text must be nonempty and bounded')
        if not isinstance(operation_id, str) or not operation_id:
            raise ValueError('operation_id required')
        target, _ = self._target(binding)
        digest = hashlib.sha256(json.dumps([binding, text], sort_keys=True).encode()).hexdigest()
        with self.runtime._transaction() as db:
            old = db.execute('SELECT * FROM assistant_native_deliveries WHERE operation_id=?',
                             (operation_id,)).fetchone()
            if old:
                if old['digest'] != digest or old['target_id'] != target.key:
                    raise ValueError('Operation identity changed')
                return {'status': 'uncertain' if old['status'] == 'sending' else old['status'],
                        'queue_id': old['queue_id'], 'replayed': True}
            db.execute('INSERT INTO assistant_native_deliveries VALUES (?,?,?,?,?,?)',
                       (operation_id, target.key, digest, 'sending', None, time.time()))
        queue_id = None
        try:
            self._target(binding)
            result = self.backend.call('thread/queue/add', {
                'threadId': target.thread_id,
                'clientUserMessageId': str(uuid.uuid5(uuid.NAMESPACE_URL, operation_id)),
                'input': [{'type': 'text', 'text': text}],
            })
            queue_id = result['queuedSubmission']['id']
            status = 'submitted'
        except Exception:
            status = 'uncertain'
        with self.runtime._transaction() as db:
            db.execute('UPDATE assistant_native_deliveries SET status=?,queue_id=? WHERE operation_id=?',
                       (status, queue_id, operation_id))
        return {'status': status, 'queue_id': queue_id, 'replayed': False}

    def poll(self, binding, cursor=None):
        target, _ = self._target(binding)
        after = int(cursor or 0)
        if after < 0:
            raise ValueError('Invalid cursor')
        with self.backend.condition:
            rows = [dict(row) for row in self.backend.events if row['_seq'] > after][:100]
        with self.runtime.lock:
            deliveries = self.runtime.connection.execute(
                'SELECT operation_id FROM assistant_native_deliveries WHERE target_id=? ORDER BY created_at DESC LIMIT 1000',
                (target.key,)).fetchall()
        clients = {str(uuid.uuid5(uuid.NAMESPACE_URL, row['operation_id'])): row['operation_id'] for row in deliveries}
        events = []
        for row in rows:
            params = row.get('params', {})
            if params.get('threadId') != target.thread_id:
                continue
            method = row['method']
            item = params.get('item', {})
            turn_id = params.get('turnId') or params.get('turn', {}).get('id')
            client_id = item.get('clientId') or item.get('client_id')
            if turn_id and client_id in clients:
                with self.runtime._transaction() as db:
                    db.execute('INSERT OR IGNORE INTO assistant_native_turns VALUES (?,?,?)',
                               (target.thread_id, turn_id, clients[client_id]))
            with self.runtime.lock:
                related = self.runtime.connection.execute(
                    'SELECT operation_id FROM assistant_native_turns WHERE thread_id=? AND turn_id=?',
                    (target.thread_id, turn_id)).fetchone() if turn_id else None
            text = None
            kind = None
            if method == 'item/completed' and item.get('type') == 'agentMessage':
                kind = 'reply' if item.get('phase') in (None, 'final_answer') else 'progress'
                text = item.get('text', '')
            elif method == 'item/completed' and item.get('type') == 'userMessage':
                kind = 'progress'
                text = '\n'.join(p.get('text', '') for p in item.get('content', []) if p.get('type') == 'text')
            elif method == 'turn/completed':
                text = params.get('turn', {}).get('status', 'unknown')
                kind = 'result' if text == 'completed' else 'blocked'
            if kind:
                event_id = f"native:{self.connection_id}:{row['_seq']}"
                events.append({'id': event_id, 'kind': kind, 'text': text,
                               'evidence_ref': event_id, 'in_reply_to': related['operation_id'] if related else None,
                               'native_item_id': item.get('id')})
        self._target(binding)
        return {'status': 'ok', 'events': events,
                'cursor': str(rows[-1]['_seq']) if rows else str(after)}


class WorkerRouter:
    def __init__(self, gateways):
        self.gateways = gateways

    def _gateway(self, binding):
        try:
            return self.gateways[binding['provider']]
        except KeyError as error:
            raise WorkerUnavailable('Unsupported worker provider') from error

    def inspect(self, binding):
        return self._gateway(binding).inspect(binding)

    def submit(self, binding, text, operation_id):
        return self._gateway(binding).submit(binding, text, operation_id)

    def poll(self, binding, cursor=None):
        return self._gateway(binding).poll(binding, cursor)
