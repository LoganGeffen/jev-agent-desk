from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from .voice_switching import SAFE_NOTICE_LABEL, request_control


def private_socket(path: Path) -> None:
    info, parent = path.stat(), path.parent.stat()
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
            or parent.st_uid != os.getuid() or parent.st_mode & 0o077):
        raise ValueError('notice endpoints must be owner-private sockets')


def notice_from_snapshot(item, runs, topics, now):
    key = item.get('supervision_id')
    label = topics.get(key)
    run = runs.get(key)
    created = item.get('created_at')
    if (not isinstance(label, str) or not SAFE_NOTICE_LABEL.fullmatch(label)
            or not run or item.get('status') != 'pending'
            or not isinstance(created, (float, int)) or isinstance(created, bool)
            or not now - 600 < created <= now
            or run.get('scope') != item.get('scope') or run.get('observation_error')):
        return None
    kind = item.get('kind')
    refs = item.get('evidence_refs')
    if not isinstance(refs, list) or refs != run.get('evidence_refs'):
        return None
    if kind == 'result':
        if run.get('status') != 'complete' or run.get('attention') != 'result_ready':
            return None
        for field in ('run_id', 'reviewer_run_id'):
            pattern = re.escape(f"agent-lead:{run.get(field)}:receipt:") + r'[0-9a-f]{64}'
            if not any(isinstance(ref, str) and re.fullmatch(pattern, ref) for ref in refs):
                return None
    elif kind != 'blocker' or run.get('attention') != 'root_action':
        return None
    notice_id = item.get('notice_id')
    if not isinstance(notice_id, str) or not notice_id or len(notice_id) > 200:
        return None
    return {'notice_id': notice_id, 'source': 'background_supervisor', 'kind': kind,
            'label': label, 'expires_at': created + 600, 'receipt_validated': kind == 'result'}


class NoticeBridge:
    def __init__(self, database: Path, topics: dict, read_snapshot, submit):
        self.database = sqlite3.connect(database)
        os.chmod(database, 0o600)
        self.database.execute('PRAGMA synchronous=FULL')
        self.database.execute('CREATE TABLE IF NOT EXISTS attempts (id TEXT PRIMARY KEY, outcome TEXT NOT NULL)')
        self.topics, self.read_snapshot, self.submit = topics, read_snapshot, submit

    def close(self):
        self.database.close()

    def poll(self, now=None):
        snapshot = self.read_snapshot()
        runs = {row['supervision_id']: row for row in snapshot['runs']}
        results = []
        for item in snapshot['inbox']:
            notice = notice_from_snapshot(item, runs, self.topics, time.time() if now is None else now)
            if notice is None:
                continue
            with self.database:
                inserted = self.database.execute('INSERT OR IGNORE INTO attempts VALUES (?, ?)',
                                                 (notice['notice_id'], 'attempting')).rowcount
            if not inserted:
                continue
            try:
                response = self.submit(notice)
                outcome = 'submitted' if response.get('ok') else 'rejected'
            except (OSError, TimeoutError, ValueError):
                outcome = 'uncertain'
            with self.database:
                self.database.execute('UPDATE attempts SET outcome=? WHERE id=?',
                                      (outcome, notice['notice_id']))
            results.append({'notice_id': notice['notice_id'], 'outcome': outcome})
        return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--supervisor', type=Path, required=True)
    parser.add_argument('--controller', type=Path, required=True)
    parser.add_argument('--topics', type=Path, required=True)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    topics = json.loads(args.topics.read_text())
    if not isinstance(topics, dict) or not all(isinstance(v, str) and SAFE_NOTICE_LABEL.fullmatch(v)
                                             for v in topics.values()):
        raise ValueError('topics must map authorized supervision IDs to short labels')
    args.state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.state.parent.stat().st_mode & 0o077:
        raise ValueError('state directory must be owner-private')

    def read():
        private_socket(args.supervisor)
        response = request_control(args.supervisor, 'status')
        if 'error' in response:
            raise ValueError('supervisor status unavailable')
        return response['result']

    def submit(notice):
        private_socket(args.controller)
        return request_control(args.controller, 'notice', notice)

    bridge = NoticeBridge(args.state, topics, read, submit)
    try:
        while True:
            try:
                print(json.dumps(bridge.poll()), flush=True)
            except (OSError, ValueError):
                print('{"status":"source_unavailable"}', flush=True)
            if args.once:
                break
            time.sleep(15)
    finally:
        bridge.close()


if __name__ == '__main__':
    main()
