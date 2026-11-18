"""Let the Claude orchestrator compact itself with instructions it chooses.

The session records one request; after its turn ends, the Stop hook starts a
detached typist that enters `/compact <instructions>` into the session's own
tmux pane, only while the input box is empty. One request gets one attempt and
is never retried.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from .rollover import atomic_json

REQUEST_TTL = 600
MAX_INSTRUCTIONS = 400
RULE = re.compile(r'^─{20,}\s*$')


def central(profile):
    from .proactive_hook import central_session
    thread = central_session(profile) or ''
    return thread.removeprefix('desk:claude:') if thread.startswith('desk:claude:') else None


def locked(path):
    stream = open(str(path) + '.lock', 'a')
    fcntl.flock(stream, fcntl.LOCK_EX)
    return stream


def read(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def request(profile, instructions, now=None):
    instructions = ' '.join(instructions.split())
    if not 1 <= len(instructions) <= MAX_INSTRUCTIONS:
        raise ValueError(f'instructions must be 1-{MAX_INSTRUCTIONS} characters')
    session = central(profile)
    if not session:
        raise ValueError('no Claude orchestrator session is configured')
    path = Path(profile['self_compact']['request'])
    with locked(path):
        current = read(path)
        if current and current.get('status') in ('requested', 'firing'):
            raise ValueError('a compaction request is already pending')
        record = {'session_id': session, 'instructions': instructions, 'requested_at': time.time() if now is None else now,
                  'status': 'requested'}
        atomic_json(path, record)
    return record


def settle(path, status, note=''):
    with locked(path):
        current = read(path) or {}
        current.update(status=status, note=note, settled_at=time.time())
        atomic_json(path, current)


def pane_hosts_hook(socket, pane):
    pid = subprocess.run(['tmux', '-S', socket, 'display-message', '-p', '-t', pane, '#{pane_pid}'],
                         capture_output=True, text=True, timeout=2).stdout.strip()
    ancestor = os.getpid()
    while ancestor > 1 and str(ancestor) != pid:
        stat = (Path('/proc') / str(ancestor) / 'stat').read_text().rsplit(')', 1)[1].split()
        ancestor = int(stat[1])
    return bool(pid) and str(ancestor) == pid


def on_stop(profile, payload, environ, spawn=subprocess.Popen, now=None):
    """Claim a pending request for this session and start the typist; returns the claim or None."""
    if not profile.get('self_compact') or payload.get('hook_event_name') != 'Stop' or payload.get('agent_id'):
        return None
    session = payload.get('session_id')
    if not session or central(profile) != session:
        return None
    path = Path(profile['self_compact']['request'])
    now = time.time() if now is None else now
    with locked(path):
        current = read(path)
        if not current or current.get('status') != 'requested' or current.get('session_id') != session:
            return None
        if now - current.get('requested_at', 0) > REQUEST_TTL:
            current.update(status='expired', settled_at=now)
            atomic_json(path, current)
            return None
        pane, socket = environ.get('TMUX_PANE', ''), environ.get('TMUX', '').split(',')[0]
        if not re.fullmatch(r'%\d+', pane) or not socket or not pane_hosts_hook(socket, pane):
            current.update(status='failed', note='Stop hook is not running inside the orchestrator pane', settled_at=now)
            atomic_json(path, current)
            return None
        current.update(status='firing', pane=pane, claimed_at=now)
        atomic_json(path, current)
    spawn([sys.executable, '-m', 'team_runtime.self_compact', 'fire', str(path), pane, socket],
          cwd=str(Path(__file__).resolve().parent.parent), start_new_session=True,
          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return current


def input_text(screen):
    """Return the prompt box text, or None when the box or an idle prompt cannot be identified."""
    lines = screen.replace(' ', ' ').splitlines()
    rules = [index for index, line in enumerate(lines) if RULE.match(line)]
    if len(rules) < 2 or any('esc to interrupt' in line for line in lines[rules[-1]:]):
        return None
    region = ' '.join(line.strip() for line in lines[rules[-2] + 1:rules[-1]]).strip()
    return region[1:].strip() if region.startswith('❯') else None


def fire(path, pane, socket, *, tmux=None, sleep=time.sleep, wait_seconds=90):
    def run(*args):
        return subprocess.run(['tmux', '-S', socket, *args], capture_output=True, text=True, timeout=5).stdout
    tmux = tmux or run
    record = read(path) or {}
    command = '/compact ' + record.get('instructions', '')
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if input_text(tmux('capture-pane', '-p', '-t', pane)) == '':
            break
        sleep(1)
    else:
        settle(path, 'skipped', 'Prompt box never idle and empty; not typed')
        return 'skipped'
    tmux('send-keys', '-t', pane, '-l', command)
    sleep(.5)
    typed = input_text(tmux('capture-pane', '-p', '-t', pane))
    if typed is None or not ' '.join(typed.split()).startswith(' '.join(command.split())[:60]):
        settle(path, 'uncertain', 'Prompt box did not show only the compaction command; Enter not pressed, no retry')
        return 'uncertain'
    tmux('send-keys', '-t', pane, 'Enter')
    settle(path, 'sent', 'Typed and submitted after the turn ended')
    return 'sent'


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='action', required=True)
    ask = commands.add_parser('request')
    ask.add_argument('--profile', required=True)
    ask.add_argument('instructions')
    typist = commands.add_parser('fire')
    typist.add_argument('path')
    typist.add_argument('pane')
    typist.add_argument('socket')
    args = parser.parse_args()
    if args.action == 'request':
        record = request(json.loads(Path(args.profile).read_text()), args.instructions)
        print(json.dumps({'status': record['status'], 'note': 'Compaction will be typed after this turn ends if the prompt box is empty.'}))
        return 0
    fire(args.path, args.pane, args.socket)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
