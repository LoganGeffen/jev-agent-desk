import hashlib
import json
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path


class TaskSessions:
    def __init__(self, app, path):
        self.app, self.path, self.lock = app, Path(path), threading.RLock()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS grants (id TEXT PRIMARY KEY, token_hash TEXT UNIQUE, body TEXT NOT NULL, result TEXT, cleanup TEXT)')
            db.commit()
        self.path.chmod(0o600)

    def issue(self, spec):
        required = {'source', 'issuer_thread', 'delegate_thread', 'task', 'user_authorization', 'allow_cleanup'}
        if not isinstance(spec, dict) or set(spec) != required or type(spec['allow_cleanup']) is not bool:
            raise ValueError('Exact task grant fields required')
        for name in ('issuer_thread', 'delegate_thread'):
            if str(uuid.UUID(spec[name])) != spec[name]:
                raise ValueError('Exact conversation UUID required')
        auth = spec['user_authorization']
        if not isinstance(auth, dict) or set(auth) != {'source_ref', 'text'} or any(not isinstance(v, str) or not v.strip() or len(v) > 8000 for v in auth.values()):
            raise ValueError('Original user authorization reference and wording required')
        task = spec['task']
        if not isinstance(task, dict) or not {'name', 'provider', 'model', 'effort', 'cwd', 'prompt'} <= set(task) <= {
                'name', 'provider', 'model', 'effort', 'cwd', 'prompt', 'permission_mode'}:
            raise ValueError('One fully specified task is required')
        if (any(not isinstance(v, str) or not v.strip() for v in task.values()) or len(task['prompt']) > 32000
                or len(task['name']) > 80 or any(ord(c) < 32 for c in task['name'])):
            raise ValueError('Task values must be nonempty bounded text')
        source = spec['source']
        from agent_launch import resolve_settings
        resolved = resolve_settings(self.app, source, {k: task[k] for k in ('provider', 'model', 'effort', 'cwd', 'permission_mode') if k in task})
        if resolved['status'] != 'ready':
            raise ValueError('Task settings must resolve before granting')
        live = self.app.validate_pane(source['tab'], source['pane'], source['identity'])
        if live.get('thread_id') != spec['issuer_thread']:
            raise ValueError('Issuer does not match exact source conversation')
        token, identifier = secrets.token_urlsafe(32), uuid.uuid4().hex
        body = {**spec, 'task': {**task, **resolved['settings']}, 'issued_at': time.time(), 'launch_deadline_at': time.time()+3600,
                'authority': 'Root-issued local bearer grant; issuer supplied user authorization and delegate thread are provenance, not machine-attested identity. Same-UID Desk trust boundary.'}
        with self.lock, closing(sqlite3.connect(self.path)) as db:
            db.execute('INSERT INTO grants VALUES (?,?,?,NULL,NULL)', (identifier, self._hash(token), json.dumps(body)))
            db.commit()
        return {'grant_id': identifier, 'token': token, 'launch_deadline_at': body['launch_deadline_at'], 'authority': body['authority']}

    @staticmethod
    def _hash(token):
        if not isinstance(token, str) or not 32 <= len(token) <= 100:
            raise ValueError('Task capability required')
        return hashlib.sha256(token.encode()).hexdigest()

    def _child(self, result):
        if not result or not result.get('ok') or result.get('status') != 'completed':
            raise ValueError('No verified owned child; uncertain launch must not be retried')
        target = {'tab': result['tab'], 'pane': result['pane'], 'identity': result['identity']}
        live = self.app.validate_pane(**{'window': target['tab'], 'pane': target['pane'], 'identity': target['identity']})
        if live.get('thread_id') != result['thread_id']:
            raise ValueError('Owned child conversation changed')
        return target, live

    def action(self, token, action):
        if action not in {'launch', 'status', 'read', 'cleanup', 'revoke'}:
            raise ValueError('Unsupported delegated task action')
        with self.lock, closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM grants WHERE token_hash=?', (self._hash(token),)).fetchone()
            if row is None:
                raise ValueError('Task capability rejected')
            body = json.loads(row['body'])
            result = json.loads(row['result']) if row['result'] else None
            if row['cleanup'] == 'revoked':
                raise ValueError('Task capability revoked')
            if action == 'revoke':
                db.execute("UPDATE grants SET cleanup='revoked' WHERE id=?", (row['id'],)); db.commit()
                return {'status': 'revoked'}
            if action == 'status':
                state = {'grant_id': row['id'], 'delegate_thread': body['delegate_thread'], 'result': result, 'cleanup': row['cleanup']}
                if result and result.get('ok') and row['cleanup'] is None:
                    try:
                        _, live = self._child(result)
                        state['child'] = {key: live.get(key) for key in ('thread_id', 'process', 'state')}
                    except ValueError:
                        state['child'] = {'status': 'identity_changed_or_unavailable'}
                return state
            if row['cleanup'] is not None:
                return {'status': row['cleanup'], 'note': 'Cleanup is never automatically retried'}
            if action == 'launch':
                if result is not None:
                    return result
                if time.time() >= body['launch_deadline_at']:
                    raise ValueError('Task launch deadline expired')
                result = {'ok': False, 'status': 'uncertain', 'note': 'Launch admitted; no automatic retry'}
                db.execute('UPDATE grants SET result=? WHERE id=?', (json.dumps(result), row['id'])); db.commit()
                task = body['task']
                result = self.app.workspace_actions.run('task-grant:'+row['id'], 'task_launch', body['source'],
                    {'overrides': {key: task[key] for key in ('provider', 'model', 'effort', 'cwd', 'permission_mode') if key in task},
                     'name': task['name'], 'prompt': task['prompt']})
                db.execute('UPDATE grants SET result=? WHERE id=?', (json.dumps(result), row['id'])); db.commit()
                return result
            with self.app.input_lock:
                target, live = self._child(result)
                history = self.app.conversation_history(**target)
                if action == 'read':
                    return history
                if not body['allow_cleanup']:
                    raise ValueError('Grant does not authorize cleanup')
                if live.get('provider') != 'codex':
                    raise ValueError('Automatic cleanup supports Codex only; retain other interactive sessions')
                agent = {**live, 'socket': self.app.socket, 'window_id': target['tab'], 'pane_id': target['pane'], 'run_dir': str(self.app.log.parent)}
                activity = self.app.activity.read(agent)
                if activity.get('state') not in {'ready', 'idle'} or any(child.get('state') not in {'ready', 'idle', 'stopped', 'failed'} for child in activity.get('agents', [])):
                    raise ValueError('Active or unknown agent activity prevents cleanup')
                turns = history.get('turns', [])
                users = [item for turn in turns for item in turn.get('items', []) if item.get('type') == 'userMessage']
                content = users[0].get('content') if len(users) == 1 else None
                if isinstance(content, list):
                    content = [{k: v for k, v in part.items() if k != 'text_elements' or v != []} if isinstance(part, dict) else part for part in content]
                if history.get('before') or content != [{'type': 'text', 'text': body['task']['prompt']}]:
                    raise ValueError('Additional or unverifiable user input prevents cleanup')
                from native_edit import require_empty_composer
                require_empty_composer(self.app.socket, {'socket': self.app.socket, 'window_id': target['tab'],
                    'pane_id': target['pane'], **{key: live[key] for key in ('thread_id', 'process', 'provider')}})
                if (live.get('state') not in {'ready', 'idle'} or history.get('missing') or not turns
                        or any(turn.get('status') != 'completed' for turn in turns)):
                    raise ValueError('Active or uncertain work prevents cleanup')
                self._child(result)
                db.execute("UPDATE grants SET cleanup='cleanup_uncertain' WHERE id=?", (row['id'],)); db.commit()
                self.app.close_pane_locked(target['tab'], target['pane'], target['identity'])
                db.execute("UPDATE grants SET cleanup='cleaned' WHERE id=?", (row['id'],)); db.commit()
                return {'status': 'cleaned', 'thread_id': result['thread_id'], 'history': 'retained'}
