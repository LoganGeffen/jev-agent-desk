from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import replace
from typing import Any

from .models import Provider, Hole
from .runtime import TeamRuntime


class TeamScheduler:
    def __init__(self, runtime: TeamRuntime, provider: Provider, max_workers: int = 2, event_limit: int = 8):
        if max_workers < 1:
            raise ValueError('max_workers must be positive')
        self.runtime = runtime
        self.provider = provider
        self.max_workers = max_workers
        self.event_limit = event_limit
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='team-role')
        self._futures: dict[Future, dict[str, Any]] = {}

    def submit_due(
        self,
        now: float | None = None,
        *,
        require_events: bool = False,
    ) -> list[Future]:
        tasks = self.runtime.schedule_due(now, require_events=require_events, event_limit=self.event_limit)
        submitted = []
        for task in tasks:
            context = self.runtime.role_context(task['task_id'])
            task['_context_gaps'] = [name for name, window in context.context_window.items()
                if window.get('content_omitted') or
                (name in {'decisions', 'commitments', 'user_intents'} and window.get('next_before'))]
            future = self._pool.submit(self.provider.run, task['role'], context)
            self._futures[future] = task
            submitted.append(future)
        return submitted

    def _finish(self, future: Future) -> dict[str, Any]:
        task = self._futures.pop(future)
        try:
            result = future.result()
        except Exception as error:
            return self.runtime.fail_task(
                task['task_id'], task['owner_id'], task['owner_generation'],
                f'{task["role"]} provider failed: {type(error).__name__}',
            )
        if task.get('_context_gaps'):
            result = replace(result, holes=tuple(result.holes) + (Hole(
                'Analysis used a bounded preview; full review remains outstanding for: ' +
                ', '.join(task['_context_gaps']) + '. Originals remain available through team_recall/team_record.'),))
        outcome = self.runtime.commit_role_result(
            task['task_id'], task['owner_id'], task['owner_generation'], result,
            consume_events=True,
        )
        publish = getattr(self.provider, "publish", None)
        if publish:
            publish(task, result, outcome)
        return outcome

    def collect_completed(self) -> list[dict[str, Any]]:
        outcomes = [self._finish(future) for future in tuple(self._futures) if future.done()]
        return sorted(outcomes, key=lambda outcome: outcome['task_id'])

    def run_due(self, now: float | None = None) -> list[dict[str, Any]]:
        submitted = self.submit_due(now)
        if not submitted:
            return []
        outcomes = [self._finish(future) for future in as_completed(submitted)]
        return sorted(outcomes, key=lambda outcome: outcome['task_id'])

    def close(self) -> list[dict[str, Any]]:
        self._pool.shutdown(wait=True)
        return self.collect_completed()
