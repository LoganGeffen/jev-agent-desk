from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .models import Finding, Hole, RoleContext, RoleResult, ToolResult


@dataclass
class SyntheticProvider:
    results: Mapping[str, RoleResult]

    def run(self, role: str, context: RoleContext) -> RoleResult:
        return self.results.get(
            role,
            RoleResult(
                summary=f'{role} inspected current shared state.',
                followup_reviewed_refs=tuple(unit['ref'] for unit in context.followup_evidence),
                findings=(Finding(f'{role} saw {len(context.pending_events)} pending source events.'),),
            ),
        )


class SyntheticReadTool:
    name = 'read_notes'
    version = '1'
    effectful = False

    def __init__(self, notes: Sequence[str]):
        self.notes = list(notes)
        self.calls = 0

    def invoke(self, arguments: Mapping[str, Any], *, target: Mapping[str, Any] | None) -> ToolResult:
        self.calls += 1
        query = str(arguments.get('query', '')).lower()
        matches = [note for note in self.notes if query in note.lower()]
        return ToolResult('verified_success', {'matches': matches}, ('synthetic:notes',))


class SyntheticEffectTool:
    name = 'update_board'
    version = '1'
    effectful = True

    def __init__(self, board: list[dict[str, Any]], status: str = 'verified_success'):
        self.board = board
        self.status = status
        self.calls = 0

    def invoke(self, arguments: Mapping[str, Any], *, target: Mapping[str, Any] | None) -> ToolResult:
        self.calls += 1
        self.board.append({'target': dict(target or {}), 'arguments': dict(arguments)})
        evidence = f'synthetic:board:{len(self.board)}'
        if self.status == 'partial_success':
            return ToolResult(self.status, {'written': True, 'missing': ['secondary-index']}, (evidence,))
        return ToolResult(self.status, {'written': True}, (evidence,))


def demo_provider() -> SyntheticProvider:
    return SyntheticProvider({
        'awareness': RoleResult(
            summary='Awareness inspected new evidence.',
            findings=(Finding('One scoped source event is awaiting disposition.', ('source:demo:1',)),),
        ),
        'task_coordination': RoleResult(
            summary='Coordination reviewed durable commitments.',
            findings=(Finding('One open commitment remains owned by the shared runtime.', ('commitment:demo',)),),
            holes=(Hole('No real communication adapter is configured.', ('demo:synthetic-only',)),),
        ),
    })
