import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import uuid
from urllib.parse import urlsplit

from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve


def message(kind, **fields):
    return {'v': 1, 'type': kind, **fields}


def character_id(target):
    return 'desk-' + hashlib.sha256(json.dumps(target, sort_keys=True).encode()).hexdigest()[:24]


class MinecraftBridge:
    def __init__(self, app, origin, voice_url, port=7878):
        self.app = app
        self.origin = origin
        self.voice_url = voice_url
        self.port = port
        self.session_id = str(uuid.uuid4())
        self.lock = threading.RLock()
        self.clients = set()
        self.targets = {}
        self.stopped = threading.Event()
        self.server = None
        self.worker = None
        self.db = sqlite3.connect(Path(app.log).parent / 'minecraft.sqlite3', check_same_thread=False)
        self.db.execute('CREATE TABLE IF NOT EXISTS sends (id TEXT PRIMARY KEY, input TEXT, receipt TEXT)')
        self.db.execute('UPDATE sends SET receipt=? WHERE receipt IS NULL', (json.dumps({
            'delivery': 'uncertain', 'text': 'Delivery is uncertain after restart. It will not be retried.'}),))
        self.db.commit()

    def snapshot(self):
        observed = self.app.observe()
        tabs = observed['tabs']
        items = self.app.attention.view(tabs, include_heard=True)
        unread = {item['id'] for item in self.app.attention.view(tabs)}
        attention = {(item['tab'], item['pane'], item['identity']): item for item in items}
        notices = self.app.reply_watch.view()
        agents, sessions, targets = [], [], {}
        skins = ('marlow', 'juniper', 'kit', 'wren')
        for tab in tabs:
            for pane in tab['panes']:
                if not pane.get('agent') or not pane.get('thread_id'):
                    continue
                target = {'tab': tab['id'], 'pane': pane['id'], 'identity': pane['identity']}
                identifier = character_id(target)
                targets[identifier] = target
                item = attention.get((tab['id'], pane['id'], pane['identity']))
                native = pane.get('state') or (tab.get('state') if len(tab['panes']) == 1 else None) or 'unknown'
                pending = bool(item and item['id'] in unread and native in ('ready', 'idle', 'needs_you'))
                needs_input = bool(item and item['needs_input'] and pending)
                state, activity, station = {
                    'working': ('thinking', 'Working', 'desk'),
                    'ready': ('idle', 'Reply available', 'desk'),
                    'idle': ('idle', 'Idle', 'desk'),
                    'stopped': ('blocked', 'Stopped', 'desk'),
                    'failed': ('error', 'Provider error', 'desk'),
                    'needs_you': ('waiting_user', 'Needs your input', 'user'),
                }.get(native, ('unknown', 'Status unknown', 'desk'))
                if pending:
                    state, station = 'waiting_user', 'user'
                    activity = 'Needs your input' if needs_input else 'Reply ready'
                name = tab['name']
                if len(tab['panes']) > 1:
                    name += f" · pane {pane['number']}"
                color = '#81A8BB' if pane['provider'] == 'codex' else '#D99A73'
                skin = skins[int(identifier[-4:], 16) % len(skins)]
                agents.append({'id': identifier, 'name': name, 'role': 'worker',
                               'title': pane['provider'].capitalize(), 'color': color, 'skin': skin,
                               'state': state, 'activity': activity, 'station': station,
                               'paused': False, 'active': True, 'engine': pane['provider']})
                session = {'agentId': identifier, 'target': target, 'state': native,
                           'needsInput': needs_input, 'unread': pending}
                if item and item.get('text'):
                    session.update(replyId=item['id'], turnId=item['turn_id'])
                    matching = [notice for notice in notices
                                if all(notice.get(key) == item.get(key)
                                       for key in ('tab', 'pane', 'identity', 'turn_id', 'text'))
                                and str(notice.get('request_id', '')).startswith('minecraft:')]
                    if len(matching) == 1:
                        session['replyRequestId'] = matching[0]['request_id'].removeprefix('minecraft:')
                sessions.append(session)
        with self.lock:
            self.targets = targets
        return message('snapshot', foreman={'version': 'Jev Desk', 'backend': 'desk', 'auth': 'ok',
                                            'message': 'Existing conversations', 'userName': 'Logan'},
                       agents=agents, tasks=[], decisions=[], repos=[], memory=[], goals=[], feed=[], logs=[],
                       desk={'enabled': True, 'sessionId': self.session_id, 'origin': self.origin,
                             'voiceUrl': self.voice_url, 'voiceConfigured': self.app.voice.config()['configured']},
                       deskSessions=sessions)

    def target(self, identifier):
        with self.lock:
            target = copy.deepcopy(self.targets.get(identifier))
        if not target:
            raise ValueError('That character is no longer attached to a conversation.')
        pane = self.app.validate_pane(target['tab'], target['pane'], target['identity'])
        if not pane.get('agent') or not pane.get('thread_id'):
            raise ValueError('The conversation identity is unresolved. Nothing was sent.')
        return target

    def send(self, body):
        request_id = body.get('requestId')
        if not isinstance(request_id, str) or str(uuid.UUID(request_id)) != request_id:
            raise ValueError('A UUID requestId is required.')
        text, source = body.get('text'), body.get('source')
        if not isinstance(text, str) or not text.strip() or len(text) > 20000:
            raise ValueError('A message must contain 1–20000 characters.')
        if source not in ('voice', 'typed'):
            raise ValueError('Unknown message source.')
        fingerprint = json.dumps([body['agentId'], text, source], ensure_ascii=False)
        with self.lock:
            existing = self.db.execute('SELECT input, receipt FROM sends WHERE id=?', (request_id,)).fetchone()
            if existing:
                if existing[0] != fingerprint:
                    raise ValueError('This requestId already belongs to different input.')
                return json.loads(existing[1])
            target = self.target(body['agentId'])
            self.db.execute('INSERT INTO sends VALUES (?, ?, NULL)', (request_id, fingerprint))
            self.db.commit()
            try:
                event = self.app.submit_literal(text, source, 'minecraft:' + request_id, target)
                delivery = event['delivery']
                receipt = {'delivery': delivery, 'text': {
                    'submitted': 'Input submitted. Waiting for its reply; its task is not complete.',
                    'uncertain': 'Delivery is uncertain. It will not be retried automatically.',
                    'not_attempted': 'Nothing was submitted. ' + (event.get('error') or 'The conversation changed.'),
                }[delivery]}
            except Exception:
                receipt = {'delivery': 'uncertain', 'text': 'Delivery is uncertain. It will not be retried automatically.'}
            self.db.execute('UPDATE sends SET receipt=? WHERE id=?', (json.dumps(receipt), request_id))
            self.db.commit()
            return receipt

    def current_reply(self, identifier):
        target = self.target(identifier)
        items = self.app.attention.view(self.app.observe()['tabs'], include_heard=True)
        item = next((item for item in items if all(item[key] == target[key] for key in target)
                     and item.get('text')), None)
        if not item:
            raise ValueError('No current completed reply is available for that conversation.')
        return item

    def dispatch(self, body, playbacks):
        if not isinstance(body, dict) or body.get('v') != 1:
            raise ValueError('Expected a protocol v1 object.')
        kind = body.get('type')
        if kind == 'ping':
            return message('pong')
        if body.get('sessionId') != self.session_id:
            raise ValueError('The Desk connection changed. Capture a fresh recipient before continuing.')
        if kind == 'desk.send':
            return self.send(body)
        if kind == 'desk.reply':
            mode = body.get('mode', 'original')
            if mode not in ('original', 'spoken'):
                raise ValueError('Unknown reply mode.')
            item = self.current_reply(body['agentId'])
            if body.get('replyId') is not None and body['replyId'] != item['id']:
                raise ValueError('That reply is no longer current. Read it again.')
            if os.environ.get('TYPESAFE_API_KEY'):
                try:
                    self.app.attention.classify([item], self.app.evaluate)
                except (ValueError, RuntimeError, OSError, KeyError):
                    pass
            rendered = self.app.readbacks.render(item['text'], mode)['text']
            current = self.current_reply(body['agentId'])
            if (current['id'], current['text']) != (item['id'], item['text']):
                raise ValueError('The reply changed during preparation. Read it again.')
            playback_id = str(uuid.uuid4())
            playbacks.clear()
            playbacks[playback_id] = (body['agentId'], copy.deepcopy(item))
            return {'agentId': body['agentId'], 'original': item['text'], 'text': rendered,
                    'replyId': item['id'], 'turnId': item['turn_id'], 'playbackId': playback_id}
        if kind == 'desk.heard':
            record = playbacks.pop(body.get('playbackId'), None)
            if not record or record[0] != body.get('agentId') or record[1]['id'] != body.get('replyId'):
                raise ValueError('That playback is no longer current.')
            item = self.current_reply(record[0])
            if (item['id'], item['text']) != (record[1]['id'], record[1]['text']):
                raise ValueError('A newer reply cannot be acknowledged by older audio.')
            self.app.heard_reply(self.app.attention.reference(item))
            return {'heard': True}
        if kind == 'desk.cancel':
            playbacks.clear()
            return {'cancelled': True}
        raise ValueError('This control is unavailable for existing Desk conversations.')

    def connection(self, socket):
        playbacks = {}
        try:
            hello = json.loads(socket.recv(timeout=10))
            if (not isinstance(hello, dict) or hello.get('v') != 1
                    or hello.get('type') != 'hello' or hello.get('protocol') != 1):
                socket.close(1008, 'Expected protocol v1 hello')
                return
            with self.lock:
                self.clients.add(socket)
            socket.send(json.dumps(self.snapshot()))
            for raw in socket:
                body = None
                try:
                    body = json.loads(raw)
                    if not isinstance(body, dict) or not isinstance(body.get('id'), str) or not 0 < len(body['id']) <= 128:
                        raise ValueError('A correlation id is required.')
                    result = self.dispatch(body, playbacks)
                    if result.get('type') == 'pong':
                        socket.send(json.dumps(result))
                    else:
                        ok = result.get('delivery', 'submitted') == 'submitted'
                        socket.send(json.dumps(message('ack', re=body['id'], ok=ok, result=result,
                                                       **({} if ok else {'error': result['text']}))))
                except (ValueError, TypeError, KeyError, RuntimeError, OSError) as error:
                    correlation = body.get('id') if isinstance(body, dict) else None
                    socket.send(json.dumps(message('ack', re=correlation, ok=False, error=str(error))))
        except (ConnectionClosed, TimeoutError, ValueError, OSError):
            pass
        finally:
            playbacks.clear()
            with self.lock:
                self.clients.discard(socket)

    @staticmethod
    def handshake(connection, request):
        hosts = request.headers.get_all('Host')
        if (request.headers.get_all('Origin') or len(hosts) != 1
                or urlsplit('http://' + hosts[0]).hostname not in ('127.0.0.1', 'localhost', '::1')):
            return connection.respond(403, 'Only native loopback clients are allowed.\n')

    def poll(self):
        while not self.stopped.wait(1):
            try:
                snapshot = self.snapshot()
                with self.lock:
                    clients = tuple(self.clients)
                for client in clients:
                    try:
                        client.send(json.dumps(snapshot))
                    except ConnectionClosed:
                        pass
            except (ValueError, RuntimeError, OSError):
                with self.lock:
                    clients = tuple(self.clients)
                    self.targets = {}
                for client in clients:
                    client.close(1011, 'Desk session observation is unavailable')

    def start(self):
        self.server = serve(self.connection, '127.0.0.1', self.port, process_request=self.handshake,
                            origins=[None], max_size=128000, ping_interval=15, close_timeout=1)
        threading.Thread(target=self.server.serve_forever, daemon=True, name='minecraft-websocket').start()
        self.worker = threading.Thread(target=self.poll, daemon=True, name='minecraft-observation')
        self.worker.start()
        return self.server.socket.getsockname()[1]

    def stop(self):
        self.stopped.set()
        if self.server:
            self.server.shutdown()
        with self.lock:
            clients = tuple(self.clients)
        for client in clients:
            client.close(1001, 'Desk stopped')
        if self.worker:
            self.worker.join(timeout=5)
        with self.lock:
            self.db.close()
