from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence


@dataclass(frozen=True)
class SourceEvent:
    event_id: str
    item_id: str
    revision: int
    payload: Mapping[str, Any]
    evidence_ref: str


@dataclass(frozen=True)
class Finding:
    text: str
    evidence_refs: Sequence[str] = ()


@dataclass(frozen=True)
class Hole:
    description: str
    evidence_refs: Sequence[str] = ()


@dataclass(frozen=True)
class DecisionProposal:
    key: str
    value: Any
    evidence_ref: str
    based_on_revision: int | None = None


@dataclass(frozen=True)
class RoleResult:
    summary: str
    findings: Sequence[Finding] = ()
    holes: Sequence[Hole] = ()
    proposals: Sequence[DecisionProposal] = ()
    followups: Sequence[Mapping[str, Any]] = ()
    followup_reviewed_refs: Sequence[str] = ()
    followup_classifications: Sequence[Mapping[str, Any]] = ()


@dataclass(frozen=True)
class RoleContext:
    task_id: str
    scope: str
    role: str
    mandate_revision: int
    user_intents: Sequence[Mapping[str, Any]]
    decisions: Sequence[Mapping[str, Any]]
    commitments: Sequence[Mapping[str, Any]]
    pending_events: Sequence[Mapping[str, Any]]
    findings: Sequence[Mapping[str, Any]]
    holes: Sequence[Mapping[str, Any]]
    context_window: Mapping[str, Any] = field(default_factory=dict)
    followups: Sequence[Mapping[str, Any]] = ()
    followup_evidence: Sequence[Mapping[str, Any]] = ()


class Provider(Protocol):
    def run(self, role: str, context: RoleContext) -> RoleResult: ...


@dataclass(frozen=True)
class ToolResult:
    status: str
    output: Mapping[str, Any] = field(default_factory=dict)
    evidence_refs: Sequence[str] = ()


class Tool(Protocol):
    name: str
    version: str
    effectful: bool

    def invoke(self, arguments: Mapping[str, Any], *, target: Mapping[str, Any] | None) -> ToolResult: ...


@dataclass(frozen=True)
class UserPrincipal:
    principal_id: str
    authenticated: bool
    scopes: frozenset[str]


class TeamRuntimeError(RuntimeError):
    pass


class AuthenticationRequired(TeamRuntimeError):
    pass


class ScopeDenied(TeamRuntimeError):
    pass


class IntakeConflict(TeamRuntimeError):
    pass


class CursorConflict(TeamRuntimeError):
    pass


class StaleRevision(TeamRuntimeError):
    pass


class Fenced(TeamRuntimeError):
    pass


class GrantDenied(TeamRuntimeError):
    pass


class EffectConflict(TeamRuntimeError):
    pass


class ConfirmedToolFailure(Exception):
    pass
