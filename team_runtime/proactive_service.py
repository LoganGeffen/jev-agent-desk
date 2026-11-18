import argparse
import fcntl
from datetime import datetime
import json
import logging
from pathlib import Path
import time
from zoneinfo import ZoneInfo

from .proactive import ProactiveStore, current_mandates, current_sources, read_database, evaluate
from .proactive_delivery import CodexConnection, InputJournal, deliver, destination_idle
from .rollover import atomic_json


def sources_healthy(config, candidate):
    cited = {(p.get('scope'), p.get('source_id')) for p in candidate['provenance'] if p.get('source_id') != 'working-brief'}
    for scope, path in config['databases'].items():
        required = {source for owner, source in cited if owner == scope}
        if not required:
            continue
        db = read_database(path)
        try:
            rows = db.execute('SELECT source_id,last_success_at,last_error FROM source_monitor_status WHERE scope=?', (scope,)).fetchall()
            rows = [r for r in rows if r['source_id'] in required]
            if len(rows) != len(required) or any(r['last_error'] or time.time() - (r['last_success_at'] or 0) > config.get('source_freshness_seconds', 600) for r in rows):
                return False
        finally:
            db.close()
    return True


def nudge_valid(config, nudge):
    hour = datetime.now(ZoneInfo(config.get('timezone', 'America/New_York'))).hour
    start, end = config.get('quiet_start', 22), config.get('quiet_end', 8)
    quiet = (hour >= start or hour < end) if start > end else start <= hour < end
    return not quiet and time.time() < nudge['expires_at'] and current_mandates(config) == nudge['mandates'] and current_sources(config) == nudge['sources'] and sources_healthy(config, nudge)


def tick_delivery(config, connect=CodexConnection):
    client = None
    store = ProactiveStore(config['db'])
    journal = InputJournal(config['input_journal'])
    try:
        if not store.connection.execute("SELECT 1 FROM nudges WHERE status='pending' LIMIT 1").fetchone():
            return {'status': 'no_pending_nudges'}
        client = connect(config['daemon_socket'])
        if not destination_idle(client, config):
            return {'status': 'conversation_busy'}
        candidate = store.claim(mandates=current_mandates(config), sources=current_sources(config),
            timezone_name=config.get('timezone', 'America/New_York'),
            quiet_start=config.get('quiet_start', 22), quiet_end=config.get('quiet_end', 8),
            cooldown_seconds=config.get('cooldown_seconds', 3600))
        if not candidate:
            return {'status': 'no_eligible_nudge'}
        outcome, note = deliver(client, journal, config, candidate, lambda nudge: nudge_valid(config, nudge))
        store.settle(candidate['id'], outcome, note=note)
        return {'status': outcome, 'candidate_id': candidate['id'], 'note': note}
    finally:
        if client:
            client.close()
        journal.close()
        store.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--evaluate-only', action='store_true')
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text())
    lock = open(str(config['db']) + '.runner.lock', 'a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    store = ProactiveStore(config['db'])
    with store.connection:
        if not args.evaluate_only:
            store.connection.execute("UPDATE nudges SET status='uncertain',outcome_note='Service restarted during delivery; no automatic retry' WHERE status='delivering'")
    store.close()
    InputJournal(config['input_journal']).close()
    due = 0
    state = {}
    while True:
        try:
            if time.monotonic() >= due:
                state['evaluation'] = evaluate(config)
                due = time.monotonic() + config.get('evaluation_seconds', 300)
            if not args.evaluate_only:
                state['delivery'] = tick_delivery(config)
            state.update(updated_at=time.time(), error=None)
        except Exception as error:
            state.update(updated_at=time.time(), error=type(error).__name__)
            logging.exception('Proactive cycle failed')
            due = time.monotonic() + config.get('evaluation_seconds', 300)
        atomic_json(Path(config['status_path']), state)
        if args.once:
            return 1 if state.get('error') else 0
        time.sleep(config.get('delivery_poll_seconds', 15))


if __name__ == '__main__':
    raise SystemExit(main())
