from __future__ import annotations

import json
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from typing import Any, Iterable

from .models import Finding, Hole, RoleResult
from .runtime import TeamRuntime
from .sweep_filter import filter_events, overflow_summary


class SweepScheduler:
    def __init__(
        self,
        runtime: TeamRuntime,
        provider: Any,
        *,
        scope: str,
        interval_seconds: float,
        max_events: int,
        max_bytes: int,
        self_emails: Iterable[str] = (),
        ledger: bool = False,
        prompt_token_budget: int = 25000,
        brain: Any | None = None,
    ):
        self.runtime, self.provider, self.scope = runtime, provider, scope
        self.interval_seconds, self.max_events, self.max_bytes = interval_seconds, max_events, max_bytes
        self.self_emails = tuple(self_emails)
        self.ledger = ledger
        self.prompt_token_budget = prompt_token_budget
        self.brain = brain
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='team-sweep')
        self._future: Future | None = None
        self._state: dict[str, Any] | None = None
        self.runtime.configure_sweep(scope, interval_seconds)

    @staticmethod
    def _gaps(context):
        return [name for name, window in context.context_window.items()
                if window.get('content_omitted') or
                (name in {'decisions', 'commitments', 'user_intents'} and window.get('next_before'))]

    def submit_due(self, now: float | None = None, *, require_events: bool = False) -> list[Future]:
        now = time.time() if now is None else now
        if self._future is not None or not self.runtime.sweep_due(self.scope, now):
            return []
        filtered = filter_events(self.runtime.pending_sweep_events(self.scope), self.self_emails)
        if not filtered.kept:
            dispositions = {event['event_id']: 'filtered:' + self._reason(event, filtered)
                            for event in filtered.filtered}
            from .loops import compact_open
            if not self.ledger or not compact_open(self.runtime.connection, self.scope)['loops']:
                self.runtime.advance_sweep(self.scope, self.interval_seconds, now, dispositions)
                return []
        selected, overflow, used = [], [], 0
        max_bytes = self.max_bytes
        activity = []
        if self.ledger:
            activity = session_activity(filtered.filtered, ACTIVITY_BYTES)
            max_bytes = min(max_bytes, self._ledger_room()) - len(json.dumps(activity, ensure_ascii=False).encode())
        for event in filtered.kept:
            cost = len(json.dumps(event['payload'], ensure_ascii=False).encode()) + 512
            if len(selected) < self.max_events and (used + cost <= max_bytes or not selected and not self.ledger):
                selected.append(event)
                used += cost
            else:
                overflow.append(event)
        tasks = self.runtime.schedule_sweep(
            self.scope, (event['event_id'] for event in selected), self.interval_seconds, now
        )
        if not tasks:
            return []
        try:
            contexts = {task['role']: self.runtime.role_context(task['task_id']) for task in tasks}
            if overflow:
                summary = {
                    'event_id': 'sweep-overflow', 'source_id': 'sweep-overflow', 'item_id': 'overflow', 'revision': 1,
                    'payload': {'kind': 'sweep_overflow_summary', 'counts_by_source': overflow_summary(overflow)},
                    'evidence_ref': 'sweep:overflow-summary', 'accepted_at': now,
                }
                contexts = {role: replace(context, pending_events=tuple(context.pending_events) + (summary,))
                            for role, context in contexts.items()}
            self._state = {
                'tasks': {task['role']: task for task in tasks},
                'contexts': contexts,
                'dispositions': {
                    **{event['event_id']: 'filtered:' + self._reason(event, filtered) for event in filtered.filtered},
                    **{event['event_id']: 'sweep overflow summarized' for event in overflow},
                },
            }
            if self.ledger:
                self.provider.last_run_metadata = {}
                payload = self._ledger_payload(contexts['awareness'], now, activity)
                self._state['ledger_payload'] = payload
                self._future = self._pool.submit(self.provider.run_ledger_sweep, payload)
            else:
                self._future = self._pool.submit(
                    self.provider.run_sweep, contexts['awareness'], contexts['task_coordination']
                )
        except Exception as error:
            if self.ledger:
                with self.runtime._transaction() as db:
                    self._record_usage(db, 'failed:' + type(error).__name__)
            for task in tasks:
                self.runtime.fail_task(task['task_id'], task['owner_id'], task['owner_generation'],
                                       f'sweep preparation failed: {type(error).__name__}')
            self._state = None
            return []
        return [self._future]

    def _ledger_room(self):
        from .loops import active_rules, compact_open
        fixed = {'open_loops': compact_open(self.runtime.connection, self.scope),
                 'user_rules': active_rules(self.runtime.connection, self.scope)}
        # 4 bytes per token, less the provider's instruction text and the payload envelope.
        return (self.prompt_token_budget - 500) * 4 - len(json.dumps(fixed, ensure_ascii=False).encode()) - 2048

    def _ledger_payload(self, context, now, activity=()):
        from .loops import active_rules, compact_open
        items = []
        for event in context.pending_events:
            if event['event_id'] == 'sweep-overflow':
                continue
            # role_context replaces oversized events with a preview that has no payload.
            payload = event['payload'] if 'payload' in event else {
                'content_omitted': True, 'record_bytes': event.get('record_bytes'), 'preview': event.get('preview')}
            items.append({'event_id': event['event_id'], 'source_id': event['source_id'],
                          'evidence_ref': event['evidence_ref'], 'accepted_at': event.get('accepted_at'),
                          'refs': item_refs(event['evidence_ref'], payload), 'payload': payload})
        items.extend(activity)
        payload = {'scope': self.scope, 'now': now, 'timezone': 'America/New_York',
                   'open_loops': compact_open(self.runtime.connection, self.scope),
                   'new_items': items, 'brain_snippets': {},
                   'user_rules': active_rules(self.runtime.connection, self.scope),
                   'prompt_token_budget': self.prompt_token_budget}
        limit = (self.prompt_token_budget - 500) * 4
        size = len(json.dumps(payload, ensure_ascii=False).encode())
        if self.brain:
            for item in items:
                query = ' '.join(str(value) for value in _leaf_text(item['payload']))[:500]
                if not query:
                    continue
                found = self.brain.search(query, self.scope, limit=3)
                cost = len(json.dumps({item['evidence_ref']: found}, ensure_ascii=False).encode()) + 2
                if size + cost > limit:
                    break
                payload['brain_snippets'][item['evidence_ref']] = found
                size += cost
        if (size + 3) // 4 > self.prompt_token_budget - 500:
            raise ValueError('ledger sweep input exceeds token budget')
        return payload

    @staticmethod
    def _reason(event, filtered):
        single = filter_events((event,))
        return next(iter(single.reasons), 'noise')

    def _finish(self) -> list[dict[str, Any]]:
        future, state = self._future, self._state
        self._future = self._state = None
        try:
            results = future.result()
        except Exception as error:
            if self.ledger:
                with self.runtime._transaction() as db:
                    self._record_usage(db, 'failed:' + type(error).__name__)
            return [self.runtime.fail_task(
                task['task_id'], task['owner_id'], task['owner_generation'],
                f'sweep provider failed: {type(error).__name__}',
            ) for task in state['tasks'].values()]
        if self.ledger:
            prior_usage_id = self.runtime.connection.execute(
                'SELECT max(usage_id) FROM sweep_usage WHERE scope=?', (self.scope,)).fetchone()[0]
            try:
                return self._finish_ledger(results, state)
            except Exception as error:
                status = 'failed:finalization:' + type(error).__name__
                with self.runtime._transaction() as db:
                    current_usage_id = db.execute(
                        'SELECT max(usage_id) FROM sweep_usage WHERE scope=?', (self.scope,)).fetchone()[0]
                    if current_usage_id is not None and current_usage_id != prior_usage_id:
                        db.execute('UPDATE sweep_usage SET status=? WHERE usage_id=?',
                                   (status, current_usage_id))
                    else:
                        self._record_usage(db, status)
                outcomes = []
                for task in state['tasks'].values():
                    current = self.runtime.task(task['task_id'])
                    if current['status'] == 'running':
                        outcomes.append(self.runtime.fail_task(
                            task['task_id'], task['owner_id'], task['owner_generation'], status))
                    else:
                        outcomes.append({'task_id': task['task_id'], 'status': current['status'],
                                         'consumed_events': 0})
                return outcomes
        outcomes = []
        for role in ('awareness', 'task_coordination'):
            task, context, result = state['tasks'][role], state['contexts'][role], results[role]
            gaps = self._gaps(context)
            if gaps:
                result = replace(result, holes=tuple(result.holes) + (Hole(
                    'Analysis used a bounded preview; full review remains outstanding for: ' +
                    ', '.join(gaps) + '. Originals remain available through team_recall/team_record.'),))
            outcome = self.runtime.commit_role_result(
                task['task_id'], task['owner_id'], task['owner_generation'], result, consume_events=True
            )
            publish = getattr(self.provider, 'publish', None)
            if publish:
                publish(task, result, outcome)
            outcomes.append(outcome)
        self.runtime.mark_sweep_processed(state['dispositions'])
        return outcomes

    def _record_usage(self, db, status=None):
        metadata = getattr(self.provider, 'last_run_metadata', {})
        db.execute('''INSERT INTO sweep_usage(scope,started_at,completed_at,input_tokens,cached_input_tokens,
            output_tokens,prompt_bytes,output_bytes,model,status) VALUES (?,?,?,?,?,?,?,?,?,?)''',
            (self.scope, metadata.get('started_at', time.time()), metadata.get('completed_at', time.time()),
             metadata.get('input_tokens'), metadata.get('cached_input_tokens'), metadata.get('output_tokens'),
             metadata.get('prompt_bytes', 0), metadata.get('output_bytes'),
             metadata.get('resolved_model') or 'gpt-5.6-sol', status or metadata.get('status', 'complete')))

    def _finish_ledger(self, value, state):
        from .loops import apply_deltas, create_notices, list_loops, render_brief
        payload = state['ledger_payload']
        allowed = [ref for item in payload['new_items'] for ref in item.get('refs') or [item['evidence_ref']]]
        published = []
        with self.runtime._transaction() as db:
            applied = apply_deltas(db, self.scope, value['deltas'], allowed)
            self._record_usage(db)
            # The ledger read every sent item in full, beyond the bounded follow-up preview.
            from .followups import evidence_units, mark_reviewed
            sent = {item['event_id'] for item in payload['new_items']}
            units = evidence_units([event for event in state['contexts']['awareness'].pending_events
                                    if event['event_id'] in sent])
            mark_reviewed(db, self.scope, state['tasks']['awareness']['task_id'],
                          [unit['ref'] for unit in units], units, payload['now'])
            rows = list_loops(db, self.scope, 'open', limit=1000)
            model_reasons = {item['loop_id']: item['reason'] for item in value['notify'][:6]}
            notices = create_notices(db, self.scope, payload['now'], model_reasons)
            lines = render_brief(rows)
            findings = tuple(Finding(line, tuple(rows[index]['evidence_refs'][:3]))
                             for index, line in enumerate(lines))
            holes = (() if not applied['rejected'] else (Hole(
                f"Rejected {len(applied['rejected'])} invalid ledger delta(s); see loop_history."),))
            marked = {unit['ref'] for unit in units}
            reviewed = tuple(unit['ref'] for unit in state['contexts']['awareness'].followup_evidence
                             if unit['ref'] not in marked)
            notice_text = ' | '.join(f"{item['notice_id']}: {item['reason']}" for item in notices)
            results = {'awareness': RoleResult(
                'Open loops ledger updated.' + ((' Notices: ' + notice_text) if notices else ''),
                findings=findings, holes=holes, followup_reviewed_refs=reviewed),
                'task_coordination': RoleResult('No eligible loop notice.' if not notices else notice_text)}
            outcomes = []
            for role in ('awareness', 'task_coordination'):
                task, context, result = state['tasks'][role], state['contexts'][role], results[role]
                gaps = self._gaps(context)
                if gaps:
                    result = replace(result, holes=tuple(result.holes) + (Hole(
                        'Analysis used a bounded preview; full review remains outstanding for: ' +
                        ', '.join(gaps) + '. Originals remain available through team_recall/team_record.'),))
                outcome = self.runtime.commit_role_result(
                    task['task_id'], task['owner_id'], task['owner_generation'], result,
                    consume_events=True, _connection=db)
                published.append((task, result, outcome))
                outcomes.append(outcome)
        publish = getattr(self.provider, 'publish', None)
        if publish:
            for task, result, outcome in published:
                publish(task, result, outcome)
        self.runtime.mark_sweep_processed(state['dispositions'])
        return outcomes

    def collect_completed(self) -> list[dict[str, Any]]:
        if self._future is None or not self._future.done():
            return []
        return sorted(self._finish(), key=lambda outcome: outcome['task_id'])

    def run_due(self, now: float | None = None) -> list[dict[str, Any]]:
        submitted = self.submit_due(now)
        if not submitted:
            return []
        try:
            submitted[0].result()
        except Exception:
            pass
        return sorted(self._finish(), key=lambda outcome: outcome['task_id'])

    def close(self) -> list[dict[str, Any]]:
        self._pool.shutdown(wait=True)
        return self.collect_completed()


def _leaf_text(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _leaf_text(child)
    elif isinstance(value, list):
        for child in value:
            yield from _leaf_text(child)


ACTIVITY_BYTES = 12 * 1024


def item_refs(evidence_ref, payload):
    """Snapshot sources share one coarse ref; expose per-message/document refs so loops cite what proves them."""
    refs = [evidence_ref]
    if not isinstance(payload, dict):
        return refs
    for message in payload.get('messages') if isinstance(payload.get('messages'), list) else ():
        if isinstance(message, dict) and message.get('id'):
            refs.append(f"gmail:message:{message['id']}")
    for document in payload.get('documents') if isinstance(payload.get('documents'), list) else ():
        if isinstance(document, dict) and document.get('id'):
            refs.append(f"drive:document:{document['id']}")
    return list(dict.fromkeys(refs))[:13]


def session_activity(events, budget):
    """Digest Logan's own session turns so the ledger can close loops he acted on outside mail and Slack."""
    sessions = {}
    turns = [event for event in events
             if isinstance(event.get('payload'), dict) and event['payload'].get('kind') == 'session_evidence']
    for event in sorted(turns, key=lambda item: str(item['payload'].get('timestamp') or '')):
        payload = event['payload']
        text = str(payload.get('text') or '').strip()
        if not text or text.startswith('<'):
            continue
        entry = sessions.setdefault(payload.get('session_id') or event['source_id'], {
            'project': payload.get('project'), 'asks': [], 'reply': None, 'first': payload.get('timestamp'),
            'last': payload.get('timestamp'), 'ref': event['evidence_ref'], 'event_id': event['event_id']})
        entry['last'], entry['ref'] = payload.get('timestamp') or entry['last'], event['evidence_ref']
        if payload.get('role') == 'user':
            entry['asks'].append(text[:300])
        else:
            entry['reply'] = text[:500]
    items, used = [], 0
    for session_id, entry in sorted(sessions.items(), key=lambda pair: str(pair[1]['last']), reverse=True):
        item = {'event_id': 'activity:' + entry['event_id'], 'source_id': 'logan-session-activity',
                'evidence_ref': entry['ref'], 'refs': [entry['ref']], 'accepted_at': None,
                'payload': {'kind': 'logan_session_activity', 'session_id': session_id, 'project': entry['project'],
                            'from': entry['first'], 'to': entry['last'], 'logan_asked': entry['asks'][-4:],
                            'latest_reply_head': entry['reply']}}
        cost = len(json.dumps(item, ensure_ascii=False).encode()) + 2
        if used + cost > budget:
            continue
        items.append(item)
        used += cost
    return items
