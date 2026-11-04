from __future__ import annotations

from typing import Any, Mapping

from .models import ScopeDenied, UserPrincipal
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
            {
                'name': 'team_intent',
                'description': 'Durably record the authenticated user’s exact natural-language directive.',
                'input_schema': {
                    'type': 'object',
                    'properties': {
                        'scope': {'type': 'string'},
                        'text': {'type': 'string'},
                        'source_ref': {'type': 'string'},
                    },
                    'required': ['scope', 'text', 'source_ref'],
                    'additionalProperties': False,
                },
            },
        ]

    def call(self, name: str, arguments: Mapping[str, Any], principal: UserPrincipal) -> Any:
        scope = str(arguments['scope'])
        if scope not in principal.scopes:
            raise ScopeDenied(scope)
        if name == 'team_context':
            return self.runtime.context(scope)
        if name == 'team_status':
            return self.runtime.status(scope)
        if name == 'team_intent':
            return self.runtime.record_user_intent(
                principal, scope, str(arguments['text']), str(arguments['source_ref'])
            )
        raise KeyError(name)
