import argparse
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .proactive_delivery import CodexConnection


COMMAND = Path.home() / 'projects/jev-workspace-integration-20261101/.run/command-desk-20261108/config.json'
STATE = Path.home() / '.local/state/jev-idle-compaction'
THRESHOLD = 120_000
COOLDOWN = 1800


class Held(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise Held(reason)


def load(path):
    return json.loads(path.read_text())


def turn_pressure(path, thread, turn, now):
    with path.open('rb') as stream:
        meta = json.loads(stream.readline())['payload']
        require(meta['id'] == thread and Path(meta['cwd']).resolve() == Path.home(), 'rollout identity changed')
        size = stream.seek(0, 2)
        stream.seek(max(0, size - 8 * 1024**2))
        if stream.tell():
            stream.readline()
        user = complete = False
        started = None
        tokens = None
        for line in stream:
            row = json.loads(line)
            if row['type'] == 'compacted':
                started = None
                continue
            if row['type'] != 'event_msg':
                continue
            p = row['payload']
            kind = p['type']
            if kind == 'task_started':
                started = p['turn_id']
                user = complete = False
                tokens = None
            if started != turn:
                continue
            if kind == 'item_completed' and p['turn_id'] == turn and p['thread_id'] == thread:
                if p['item'].get('type') in ('UserMessage', 'userMessage'):
                    user = True
            if kind == 'token_count' and p.get('info'):
                tokens = p['info']['last_token_usage']['total_tokens']
            if kind == 'task_complete' and p['turn_id'] == turn:
                complete = True
                ended = datetime.fromisoformat(row['timestamp']).timestamp()
        require(started == turn and user and complete and type(tokens) is int, 'latest user turn or usage unverified')
        require(3 <= now - ended <= 300, 'turn outside idle observation window')
        return tokens


def owner(command, thread):
    config = load(command)
    require(config['thread_id'] == thread and Path(config['project']).resolve() == Path.home(), 'owner changed')
    return config


def inspect(cl, thread, now):
    t = cl.call('thread/read', {'threadId': thread, 'includeTurns': False})['thread']
    require(t['id'] == thread and t.get('sessionId') == thread and not t.get('parentThreadId')
            and Path(t['cwd']).resolve() == Path.home(), 'thread identity changed')
    require(t['status']['type'] == 'idle', 'thread ' + t['status']['type'])
    path = Path(t['path']).resolve()
    require(path.is_relative_to((Path.home() / '.codex/sessions').resolve()), 'unrecognized rollout path')
    turns = cl.call('thread/turns/list', {'threadId': thread, 'sortDirection': 'desc', 'limit': 1, 'itemsView': 'notLoaded'})['data']
    require(turns and turns[0]['status'] == 'completed', 'no completed latest turn')
    turn = turns[0]['id']
    tokens = turn_pressure(path, thread, turn, now)
    require(tokens >= THRESHOLD, 'below threshold')
    queue = cl.call('thread/queue/list', {'threadId': thread})
    require(not queue['data'] and not queue.get('nextCursor'), 'queued user input')
    return turn, tokens


def gate(state, thread):
    proof = state / 'phone-verification.json'
    if not proof.exists():
        return False
    d = load(proof)
    return (d.get('thread_id') == thread and d.get('app_voice_hook_verified') is True
            and d.get('app_voice_after_compaction_verified') is True)


def tick(command, state, thread, apply, connect=CodexConnection, clock=time.time):
    config = owner(command, thread)
    enabled = gate(state, thread)
    with closing(connect(config['daemon_socket'])) as cl:
        try:
            turn, tokens = inspect(cl, thread, clock())
        except Held as exc:
            return {'status': 'held', 'reason': str(exc), 'phone_verified': enabled}
        result = {'thread': thread, 'turn': turn, 'tokens': tokens}
        if not apply or not enabled:
            return dict(result, status='held', reason='dry run' if enabled else 'phone verification pending')
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(state / 'attempts.sqlite', timeout=2)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS attempts(thread TEXT, turn TEXT, at REAL, status TEXT, PRIMARY KEY(thread,turn))')
            db.execute('BEGIN IMMEDIATE')
            require(not db.execute('SELECT 1 FROM attempts WHERE thread=? AND (turn=? OR at>? OR status IN ("attempting","uncertain"))',
                                   (thread, turn, clock()-COOLDOWN)).fetchone(), 'duplicate, cooldown, or unsettled attempt')
            require(owner(command, thread)['daemon_socket'] == config['daemon_socket'] and gate(state, thread), 'owner or gate changed')
            second, _ = inspect(cl, thread, clock())
            require(second == turn, 'latest turn changed')
            # Commit before the RPC: even a crash or lost acknowledgement must not cause a retry.
            db.execute('INSERT INTO attempts VALUES(?,?,?,?)', (thread, turn, clock(), 'attempting'))
            db.commit()
            status = 'uncertain'
            try:
                cl.call('thread/compact/start', {'threadId': thread})
                status = 'submitted'
            finally:
                with db:
                    db.execute('UPDATE attempts SET status=? WHERE thread=? AND turn=?', (status, thread, turn))
            return dict(result, status=status)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--thread', required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        result = tick(COMMAND, STATE, args.thread, args.apply)
    except Held as exc:
        result = {'status':'held','reason':str(exc)}
    print(json.dumps(result))


if __name__ == '__main__':
    main()
