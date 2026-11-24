from __future__ import annotations

import json
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from typing import Any, Iterable

from .models import Hole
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
    ):
        self.runtime, self.provider, self.scope = runtime, provider, scope
        self.interval_seconds, self.max_events, self.max_bytes = interval_seconds, max_events, max_bytes
        self.self_emails = tuple(self_emails)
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
            self.runtime.advance_sweep(self.scope, self.interval_seconds, now, dispositions)
            return []
        selected, overflow, used = [], [], 0
        for event in filtered.kept:
            cost = len(json.dumps(event['payload'], ensure_ascii=False).encode()) + 512
            if len(selected) < self.max_events and (not selected or used + cost <= self.max_bytes):
                selected.append(event)
                used += cost
            else:
                overflow.append(event)
        tasks = self.runtime.schedule_sweep(
            self.scope, (event['event_id'] for event in selected), self.interval_seconds, now
        )
        if not tasks:
            return []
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
        self._future = self._pool.submit(
            self.provider.run_sweep, contexts['awareness'], contexts['task_coordination']
        )
        return [self._future]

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
            return [self.runtime.fail_task(
                task['task_id'], task['owner_id'], task['owner_generation'],
                f'sweep provider failed: {type(error).__name__}',
            ) for task in state['tasks'].values()]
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
