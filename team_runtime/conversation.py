from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .models import AuthenticationRequired, ScopeDenied, UserPrincipal
from .runtime import TeamRuntime


class ConversationTools:
    def __init__(self, runtime: TeamRuntime):
        self.runtime = runtime

    @staticmethod
    def schemas() -> list[dict[str, Any]]:
        return [
            {
                'name': 'team_context',
                'description': 'Read current scoped decisions, commitments, evidence findings, and unresolved holes.',
                'input_schema': {
                    'type': 'object',
                    'properties': {'scope': {'type': 'string'}},
                    'required': ['scope'],
                    'additionalProperties': False,
                },
            },
            {
                'name': 'team_status',
                'description': 'Read scoped responsibility, task, and effect status.',
                'input_schema': {
                    'type': 'object',
                    'properties': {'scope': {'type': 'string'}},
                    'required': ['scope'],
                    'additionalProperties': False,
                },
            },
        ]

    def call(self, name: str, arguments: Mapping[str, Any], principal: UserPrincipal) -> Any:
        if not isinstance(principal, UserPrincipal) or principal.authenticated is not True:
            raise AuthenticationRequired('authenticated user required')
        if name not in ('team_context', 'team_status'):
            raise KeyError(name)
        if not isinstance(arguments, Mapping) or set(arguments) != {'scope'}:
            raise ValueError('Expected only a scope argument')
        scope = arguments['scope']
        if not isinstance(scope, str) or not scope.strip():
            raise ValueError('Scope must be a nonempty string')
        if scope not in principal.scopes:
            raise ScopeDenied(scope)
        if name == 'team_context':
            return self.runtime.context(scope)
        return self.runtime.status(scope)
