from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from .models import Provider
from .runtime import TeamRuntime


class TeamScheduler:
    def __init__(self, runtime: TeamRuntime, provider: Provider, max_workers: int = 2):
        self.runtime = runtime
        self.provider = provider
        self.max_workers = max_workers

    def run_due(self, now: float | None = None) -> list[dict[str, Any]]:
        tasks = self.runtime.schedule_due(now)
        if not tasks:
            return []
        outcomes: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix='team-role') as pool:
            futures = {
                pool.submit(self.provider.run, task['role'], self.runtime.role_context(task['task_id'])): task
                for task in tasks
            }
            for future in as_completed(futures):
                task = futures[future]
                try:
                    result = future.result()
                except Exception as error:
                    outcome = self.runtime.fail_task(
                        task['task_id'], task['owner_id'], task['owner_generation'],
                        f'{task["role"]} provider failed: {type(error).__name__}',
                    )
                else:
                    outcome = self.runtime.commit_role_result(
                        task['task_id'], task['owner_id'], task['owner_generation'], result
                    )
                outcomes.append(outcome)
        return sorted(outcomes, key=lambda outcome: outcome['task_id'])
