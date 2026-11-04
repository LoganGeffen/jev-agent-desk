from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import tempfile
import threading
import time
import uuid

from .connected_sources import NativeApps
from .sources import read_metadata


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class Rollover:
    def __init__(self, config, host, client=None, clock=time.time):
        self.config, self.host = config, host
        self.client = client or NativeApps()
        self.clock = clock
        self.directory = Path(config['directory'])
        self.binding_path = self.directory / 'bindings.json'
        self.state_path = self.directory / 'state.json'
        self.state = read_metadata(self.state_path) if self.state_path.exists() else {'phase': 'idle'}

    def save(self, **values):
        self.state.update(values, updated_at=self.clock())
        atomic_json(self.state_path, self.state)

    def observe(self, binding):
        self.client.start()
        thread = binding['thread_id']
        metadata = self.client.rpc('thread/read', {'threadId': thread})['thread']
        if metadata['id'] != thread or Path(metadata['cwd']).resolve() != Path(self.config['project']).resolve():
            raise ValueError('native source identity changed')
        turns, cursor = [], None
        for _ in range(20):
            args = {'threadId': thread, 'limit': 20, 'sortDirection': 'desc', 'itemsView': 'summary'}
            if cursor:
                args['cursor'] = cursor
            page = self.client.rpc('thread/turns/list', args)
            turns.extend(page['data'])
            cursor = page.get('nextCursor')
            if len(turns) >= self.config['max_turns'] or not cursor:
                break
        latest = turns[0] if turns else {}
        checkpoint = []
        for turn in turns[:3]:
            items = []
            for item in turn['items']:
                if item.get('type') == 'userMessage':
                    text = '\n'.join(part.get('text', '') for part in item.get('content', []) if part.get('type') == 'text')
                elif item.get('type') == 'agentMessage':
                    text = item.get('text', '')
                else:
                    continue
                items.append({'id': item['id'], 'type': item['type'], 'text': text[:1000],
                              'content_omitted': len(text) > 1000, 'digest': digest(text),
                              'native_ref': f"{thread}/{turn['id']}/{item['id']}"})
            selected = [item for item in items if item['type'] == 'userMessage'][-3:] + [item for item in items if item['type'] == 'agentMessage'][-3:]
            checkpoint.append({'id': turn['id'], 'status': turn['status'], 'items': selected,
                               'items_omitted': len(items) - len(selected)})
        return {'head': digest(latest), 'idle': latest.get('status') == 'completed',
                'completed_turns': sum(t.get('status') == 'completed' for t in turns),
                'turns': checkpoint}

    def receiver(self, operation, *, require_link=True):
        directory = Path(operation['packet'])
        if not (directory / 'CONTEXT_RECEIPT.json').exists() or not (directory / 'RECEIVER.json').exists():
            return None
        if not self.host.receipt(directory):
            raise ValueError('successor receipt rejected')
        if hasattr(self.host, 'validate_context'):
            self.host.validate_context(directory)
        if require_link and hasattr(self.host, 'recover_launch'):
            linked = self.host.recover_launch(directory, operation['source'])
            if not linked or linked['successor_pane'] != operation['successor_pane']:
                raise ValueError('successor launch identity changed')
        successor = self.host.inspect_successor(operation['successor_pane'])
        self.observe(successor)
        thread = successor['thread_id']
        page = self.client.rpc('thread/turns/list', {'threadId': thread, 'limit': 20,
            'sortDirection': 'asc', 'itemsView': 'summary'})
        turns = page['data']
        if not turns:
            raise ValueError('successor bootstrap missing')
        expected = f"Boot exclusively from {directory / 'BOOTSTRAP.md'}."
        bootstrap = [item for item in turns[0]['items'] if item.get('type') == 'userMessage'
            and len(item.get('content', [])) == 1 and item['content'][0].get('type') == 'text'
            and item['content'][0].get('text') == expected]
        if len(bootstrap) != 1:
            raise ValueError('successor bootstrap identity ambiguous')
        receipt = read_metadata(directory / 'RECEIVER.json')
        if set(receipt) != {'bootstrap_item_ids'} or receipt['bootstrap_item_ids'] != [bootstrap[0]['id']]:
            raise ValueError('successor bootstrap exclusion rejected')
        successor.update(after_turn_id=turns[0]['id'], excluded_user_item_ids=[bootstrap[0]['id']],
                         excluded_user_item_digests={bootstrap[0]['id']: digest(bootstrap[0]['content'])})
        return successor

    def tick(self):
        bindings = read_metadata(self.binding_path)
        current = next(e for e in bindings['entries'] if e['thread_id'] == bindings['active_thread'])
        phase = self.state['phase']
        if phase in {'held', 'uncertain'}:
            return
        if phase == 'launching':
            operation = self.state['operation']
            try:
                recovered = self.host.recover_launch(operation['packet'], operation['source']) if hasattr(self.host, 'recover_launch') else None
            except Exception:
                recovered = None
            if recovered:
                operation['successor_pane'] = recovered['successor_pane']
                self.save(phase='waiting', operation=operation)
                return
            self.save(phase='uncertain', reason='Launch may have occurred; automatic retry prohibited.')
            return
        if phase == 'activating':
            self.activate()
            return
        if phase == 'waiting':
            operation = self.state['operation']
            if self.clock() - operation['created_at'] > self.config['receipt_timeout']:
                self.save(phase='held', reason='Successor readiness timed out; source remains active.')
                return
            successor = self.receiver(operation)
            if successor is None:
                return
            if self.observe(current)['head'] != operation['head']:
                self.save(phase='held', reason='Source changed during boot; source remains active and successor remains parked.')
                return
            if successor['thread_id'] in {e['thread_id'] for e in bindings['entries']}:
                raise ValueError('successor is already bound')
            operation['successor'] = successor
            self.save(phase='activating', operation=operation)
            self.activate()
            return
        observation = self.observe(current)
        if observation['head'] != self.state.get('head'):
            self.save(head=observation['head'], stable_since=self.clock())
            return
        if (not observation['idle'] or observation['completed_turns'] < self.config['max_turns'] or
                self.clock() - self.state['stable_since'] < self.config['quiet_seconds']):
            return
        if len(bindings['entries']) >= 100:
            self.save(phase='held', reason='Capture binding capacity reached; active capture is unchanged.')
            return
        observed_identity = self.host.inspect_successor(current['pane'], expected_thread_id=current['thread_id'])
        if any(key in current and observed_identity.get(key) != current[key] for key in ('pane_pid', 'process_start', 'agent_pid', 'agent_start')):
            raise ValueError('source pane process identity changed')
        if hasattr(self.host, 'release_pair'):
            self.host.release_pair(current)
        operation = {'id': uuid.uuid4().hex, 'generation': bindings['generation'],
                     'source': current, 'head': observation['head'], 'created_at': self.clock()}
        self.save(phase='preparing', operation=operation)
        packet = self.host.prepare(current, observation, self.directory / 'operations' / operation['id'])
        if self.observe(current)['head'] != observation['head']:
            self.save(phase='idle', head=None, reason='Source changed before launch; checkpoint will be rebuilt.')
            return
        operation['packet'] = str(packet)
        self.save(phase='launching', operation=operation)
        try:
            result = self.host.launch(packet, current)
        except Exception:
            self.save(phase='uncertain', reason='Launch outcome uncertain; source remains active; no automatic retry.')
            raise
        operation['successor_pane'] = result['successor_pane']
        self.save(phase='waiting', operation=operation, last_error=None)

    def activate(self):
        operation = self.state['operation']
        bindings = read_metadata(self.binding_path)
        successor = operation['successor']
        uncommitted = bindings['generation'] == operation['generation']
        verified = self.receiver(operation, require_link=uncommitted)
        if not verified or any(verified.get(key) != successor.get(key)
                for key in ('thread_id', 'pane', 'pane_pid', 'process_start', 'agent_pid', 'agent_start')):
            self.save(phase='held', reason='Successor identity changed before activation.')
            return
        if bindings['generation'] == operation['generation']:
            if bindings['active_thread'] != operation['source']['thread_id']:
                raise ValueError('source binding changed')
            if self.observe(operation['source'])['head'] != operation['head']:
                self.save(phase='held', reason='Source changed before activation.')
                return
            current_identity = self.host.inspect_successor(operation['source']['pane'], expected_thread_id=operation['source']['thread_id'])
            if any(key in operation['source'] and current_identity.get(key) != operation['source'][key]
                    for key in ('pane_pid', 'process_start', 'agent_pid', 'agent_start')):
                self.save(phase='held', reason='Source process changed before activation.')
                return
            if len(bindings['entries']) >= 100:
                self.save(phase='held', reason='Capture binding capacity reached; active capture is unchanged.')
                return
            bindings['generation'] += 1
            successor['generation'] = bindings['generation']
            bindings['active_thread'] = successor['thread_id']
            bindings['entries'].append(successor)
            atomic_json(self.binding_path, bindings)
        elif bindings['generation'] != operation['generation'] + 1 or bindings['active_thread'] != successor['thread_id']:
            raise ValueError('binding generation conflict')
        atomic_json(Path(operation['packet']) / 'ACTIVE.json', {
            'operation_id': operation['id'], 'generation': bindings['generation'],
            'thread_id': successor['thread_id'], 'capture_bound': True,
            'binding': {**successor, 'project': bindings['project'], 'generation': bindings['generation']}})
        self.host.focus(successor['pane'])
        self.save(phase='idle', head=None, last_transfer=operation, reason=None, last_error=None)

    def step(self):
        try:
            self.tick()
        except Exception as error:
            phase = self.state['phase']
            if phase in {'activating', 'waiting', 'uncertain'}:
                self.save(last_error=type(error).__name__)
            else:
                self.save(phase='held', reason=type(error).__name__)
            self.client.close()


def run(config_path):
    from .rollover_packet import HandoffHost
    config = read_metadata(Path(config_path))
    if (type(config['max_turns']) is not int or not 2 <= config['max_turns'] <= 200 or
            config['quiet_seconds'] < 10 or config['receipt_timeout'] < 30 or config['poll_seconds'] < 5):
        raise ValueError('invalid rollover intervals')
    directory = Path(config['directory'])
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        raise PermissionError('rollover directory must be private')
    with (directory / 'owner.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        controller = Rollover(config, HandoffHost(config))
        stop = threading.Event()
        for name in (signal.SIGINT, signal.SIGTERM):
            signal.signal(name, lambda *_: stop.set())
        try:
            while not stop.is_set():
                controller.step()
                stop.wait(config['poll_seconds'])
        finally:
            controller.client.close()
