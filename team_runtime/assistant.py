"""Durable assistant conversation and backing-turn orchestration.

The service records the ordered conversation (user input, backing replies,
voice utterances and renditions, worker exchanges) in the TeamRuntime database
and routes each user turn to exactly one recipient: the home backing reasoner
or the bound worker. Decisions, commitments, user intents, worker targets and
source events are written only through TeamRuntime's existing APIs.

Authority rules:
- Changes proposed by the reasoner are applied only for a non-stale turn whose
  trigger is the authenticated user's own event, and are attributed to it.
  Evidence-triggered turns may flag commitments but only propose decisions.
- A reply whose basis (conversation turn, recipient, scope mandate) moved during
  inference is retained as stale and is never deliverable or rendered.
- Worker submissions and backing attempts interrupted by a restart become
  uncertain and are never retried automatically.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, Sequence

from . import assistant_store as store
from .conversation import ConversationTools
from .models import (
    AuthenticationRequired,
    CursorConflict,
    DecisionProposal,
    IntakeConflict,
    ScopeDenied,
    SourceEvent,
    StaleRevision,
    TeamRuntimeError,
    UserPrincipal,
)
from .runtime import TeamRuntime


HOME = 'home'
MODALITIES = {'text', 'voice_transcript'}
PLAYBACK_NEXT = {'generated': {'started', 'completed', 'interrupted', 'failed'},
                 'started': {'completed', 'interrupted', 'failed'}}
WORKER_EVENT_KINDS = {'reply', 'progress', 'result', 'blocked', 'question'}
ATTENTION_KINDS = {'result', 'blocked', 'question'}
FLAG_STATES = {'blocked', 'at_risk', 'clear'}
TEXT_LIMIT = 1200

CHANGE_SCHEMAS = [
    {'type': 'object', 'properties': {'kind': {'const': 'revise_commitment'}, 'commitment_id': {'type': 'string'},
                                      'text': {'type': 'string', 'maxLength': 500},
                                      'expected_revision': {'type': 'integer', 'minimum': 1}},
     'required': ['kind', 'commitment_id', 'text', 'expected_revision'], 'additionalProperties': False},
    {'type': 'object', 'properties': {'kind': {'const': 'commitment'}, 'text': {'type': 'string', 'maxLength': 500}},
     'required': ['kind', 'text'], 'additionalProperties': False},
    {'type': 'object', 'properties': {'kind': {'const': 'correction'}, 'key': {'type': 'string', 'maxLength': 120},
                                      'value': {}, 'expected_revision': {'type': 'integer', 'minimum': 0}},
     'required': ['kind', 'key', 'value', 'expected_revision'], 'additionalProperties': False},
    {'type': 'object', 'properties': {'kind': {'const': 'close_commitment'}, 'commitment_id': {'type': 'string'},
                                      'expected_revision': {'type': 'integer', 'minimum': 1}},
     'required': ['kind', 'commitment_id', 'expected_revision'], 'additionalProperties': False},
    {'type': 'object', 'properties': {'kind': {'const': 'flag_commitment'}, 'commitment_id': {'type': 'string'},
                                      'state': {'enum': sorted(FLAG_STATES)}, 'reason': {'type': 'string', 'maxLength': 500},
                                      'evidence_ref': {'type': 'string'}},
     'required': ['kind', 'commitment_id', 'state', 'reason', 'evidence_ref'], 'additionalProperties': False},
]
REPLY_SCHEMA = {
    'type': 'object',
    'properties': {
        'reply': {'type': 'string', 'maxLength': 4000},
        'changes': {'type': 'array', 'maxItems': 8, 'items': {'anyOf': CHANGE_SCHEMAS}},
        'evidence_refs': {'type': 'array', 'maxItems': 32, 'items': {'type': 'string'}},
    },
    'required': ['reply', 'changes', 'evidence_refs'],
    'additionalProperties': False,
}
ACTION_SCHEMA = {'anyOf': [
    {'type': 'null'},
    {'type': 'object', 'properties': {'kind': {'enum': ['select_worker', 'launch_worker']},
        'worker': {'type': 'string'}, 'forward_original': {'type': 'boolean'}},
     'required': ['kind', 'worker', 'forward_original'], 'additionalProperties': False},
    {'type': 'object', 'properties': {'kind': {'const': 'delegate'},
        'assignment': {'type': 'string'}, 'mission': {'type': 'string', 'maxLength': 4000}},
     'required': ['kind', 'assignment', 'mission'], 'additionalProperties': False},
]}


class RequestConflict(TeamRuntimeError):
    """A request ID was reused for a different operation or arguments."""


@dataclass(frozen=True)
class AssistantTurn:
    conversation_id: str
    scope: str
    trigger: Mapping[str, Any]
    basis_revision: int
    mandate_revision: int
    user_authority: bool
    context: Mapping[str, Any]
    read: Callable[[str, Mapping[str, Any]], Any]
    tool_schemas: Sequence[Mapping[str, Any]] = field(default_factory=tuple)


class ReasoningProvider(Protocol):
    def respond(self, turn: AssistantTurn) -> Mapping[str, Any]: ...


class WorkerGateway(Protocol):
    def inspect(self, binding: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def submit(self, binding: Mapping[str, Any], text: str, operation_id: str) -> Mapping[str, Any]: ...
    def poll(self, binding: Mapping[str, Any], cursor: str | None) -> Mapping[str, Any]: ...


def decode_reply(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not {'reply', 'changes', 'evidence_refs'} <= set(value) or set(value) - {'reply', 'changes', 'evidence_refs', 'attention', 'action'}:
        raise ValueError('reply must have exactly reply, changes and evidence_refs')
    if not isinstance(value['reply'], str) or not value['reply'].strip() or len(value['reply']) > 4000:
        raise ValueError('reply text must be nonempty and at most 4000 characters')
    refs = value['evidence_refs']
    if not isinstance(refs, list) or len(refs) > 32 or any(not isinstance(ref, str) for ref in refs):
        raise ValueError('invalid evidence_refs')
    if value.get('attention', 'context') not in {'context', 'nudge'}:
        raise ValueError('invalid attention classification')
    action = value.get('action')
    if action is not None:
        if not isinstance(action, Mapping):
            raise ValueError('invalid action')
        if action.get('kind') in {'select_worker', 'launch_worker'}:
            if set(action) != {'kind', 'worker', 'forward_original'} or not isinstance(action['worker'], str) or type(action['forward_original']) is not bool:
                raise ValueError('invalid worker action')
        elif action.get('kind') == 'delegate':
            if set(action) != {'kind', 'assignment', 'mission'} or any(not isinstance(action[k], str) or not action[k].strip() for k in ('assignment', 'mission')) or len(action['mission']) > 4000:
                raise ValueError('invalid delegation action')
        else:
            raise ValueError('unknown action')
    changes = value['changes']
    if not isinstance(changes, list) or len(changes) > 8:
        raise ValueError('invalid changes')
    for change in changes:
        if not isinstance(change, Mapping):
            raise ValueError('change must be an object')
        schema = next((s for s in CHANGE_SCHEMAS if s['properties']['kind']['const'] == change.get('kind')), None)
        if schema is None or set(change) != set(schema['required']):
            raise ValueError(f'invalid change {change.get("kind")!r}')
        for key in ('text', 'key', 'commitment_id', 'reason', 'evidence_ref'):
            if key in change and (not isinstance(change[key], str) or not change[key].strip()):
                raise ValueError(f'change {key} must be a nonempty string')
        if 'expected_revision' in change and (type(change['expected_revision']) is not int or change['expected_revision'] < 0):
            raise ValueError('expected_revision must be a nonnegative integer')
        if change['kind'] == 'flag_commitment' and change['state'] not in FLAG_STATES:
            raise ValueError('invalid commitment flag state')
        store.canonical(change)
    return {'reply': value['reply'], 'changes': [dict(change) for change in changes], 'evidence_refs': list(refs),
            'attention': value.get('attention', 'context'), 'action': action}


def _id(prefix: str) -> str:
    return f'{prefix}_{uuid.uuid4().hex}'


def _clip(text: Any, limit: int = TEXT_LIMIT) -> Any:
    if isinstance(text, str) and len(text) > limit:
        return text[:limit] + '…'
    return text


class AssistantService:
    def __init__(self, runtime: TeamRuntime, provider: ReasoningProvider, gateway: WorkerGateway | None = None, *,
                 clock: Callable[[], float] = time.time, source_freshness_seconds: float = 900,
                 recent_limit: int = 24, context_bytes: int = 48 * 1024):
        self.runtime = runtime
        self.provider = provider
        self.gateway = gateway
        self.action_handler = None
        self.context_enricher = None
        self.clock = clock
        self.tools = ConversationTools(runtime)
        self.source_freshness_seconds = source_freshness_seconds
        self.recent_limit = recent_limit
        self.context_bytes = context_bytes
        with runtime.lock:
            store.install_schema(runtime.connection)
        self.recovered = self.recover()

    # ----- storage helpers -------------------------------------------------

    def _tx(self):
        return self.runtime._transaction()

    def _row(self, query: str, args: Sequence[Any] = ()) -> dict[str, Any] | None:
        with self.runtime.lock:
            row = self.runtime.connection.execute(query, args).fetchone()
            return dict(row) if row else None

    def _rows(self, query: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self.runtime.lock:
            return [dict(row) for row in self.runtime.connection.execute(query, args).fetchall()]

    def _insert_event(self, connection, conversation: Mapping[str, Any], kind: str, actor: str, *,
                      text: str | None = None, payload: Mapping[str, Any] | None = None, status: str = 'recorded',
                      reply_to: str | None = None, principal_id: str | None = None, event_id: str | None = None,
                      recipient: tuple[str | None, int | None] | None = None) -> dict[str, Any]:
        event_id = event_id or _id('ae')
        now = self.clock()
        target, generation = recipient if recipient is not None else (
            conversation['recipient_target_id'], conversation['recipient_generation'])
        connection.execute(
            '''INSERT INTO assistant_events (event_id,conversation_id,scope,kind,actor,principal_id,
               recipient_target_id,recipient_generation,basis_revision,reply_to,text,payload,status,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (event_id, conversation['conversation_id'], conversation['scope'], kind, actor, principal_id, target,
             generation, conversation['basis_revision'], reply_to, text, store.canonical(dict(payload or {})),
             status, now, now))
        return store.event_row(connection.execute('SELECT * FROM assistant_events WHERE event_id=?', (event_id,)).fetchone())

    @staticmethod
    def _conversation_in(connection, conversation_id: str) -> dict[str, Any]:
        row = connection.execute('SELECT * FROM assistant_conversations WHERE conversation_id=?',
                                 (conversation_id,)).fetchone()
        if not row:
            raise KeyError(conversation_id)
        return dict(row)

    def _advance_basis(self, connection, conversation: dict[str, Any], **recipient) -> dict[str, Any]:
        fields = {'basis_revision': conversation['basis_revision'] + 1, 'updated_at': self.clock(), **recipient}
        connection.execute(
            f"UPDATE assistant_conversations SET {','.join(f'{key}=?' for key in fields)} WHERE conversation_id=?",
            (*fields.values(), conversation['conversation_id']))
        return conversation | fields

    def _event(self, conversation_id: str, event_id: str) -> dict[str, Any]:
        row = self._row('SELECT * FROM assistant_events WHERE event_id=? AND conversation_id=?',
                        (event_id, conversation_id))
        if row is None:
            raise KeyError(event_id)
        row['payload'] = json.loads(row['payload'])
        return row

    def _update_event(self, connection, event_id: str, status: str, payload: Mapping[str, Any] | None = None) -> None:
        if payload is None:
            connection.execute('UPDATE assistant_events SET status=?,updated_at=? WHERE event_id=?',
                               (status, self.clock(), event_id))
        else:
            connection.execute('UPDATE assistant_events SET status=?,payload=?,updated_at=? WHERE event_id=?',
                               (status, store.canonical(dict(payload)), self.clock(), event_id))

    @staticmethod
    def _mandate_in(connection, scope: str) -> int:
        row = connection.execute('SELECT revision FROM mandates WHERE scope=?', (scope,)).fetchone()
        return row['revision'] if row else 0

    # ----- request idempotency ---------------------------------------------

    def _claim(self, conversation_id: str, request_id: str, operation: str, arguments: Any) -> dict[str, Any] | None:
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
            raise ValueError('request_id must be a nonempty string of at most 200 characters')
        digest = store.fingerprint(operation, arguments)
        with self._tx() as connection:
            row = connection.execute('SELECT * FROM assistant_requests WHERE conversation_id=? AND request_id=?',
                                     (conversation_id, request_id)).fetchone()
            if row is None:
                connection.execute('INSERT INTO assistant_requests VALUES (?,?,?,?,NULL,?)',
                                   (conversation_id, request_id, operation, digest, self.clock()))
                return None
        if row['operation'] != operation or row['fingerprint'] != digest:
            raise RequestConflict(f'request {request_id!r} was already used for a different call')
        result = json.loads(row['result']) if row['result'] else None
        if result is None or result.get('status') == 'in_progress':
            attempt = None
            if result and result.get('event_id'):
                attempt = self._row('SELECT * FROM assistant_attempts WHERE trigger_event_id=? ORDER BY created_at DESC',
                                    (result['event_id'],))
            if attempt and attempt['status'] == 'running':
                return {**(result or {}), 'status': 'in_progress', 'replayed': True}
            return {**(result or {}), 'status': 'uncertain', 'replayed': True,
                    'detail': 'the original request did not record an outcome; it is not repeated automatically'}
        return {**result, 'replayed': True}

    def _finish(self, connection, conversation_id: str, request_id: str, result: Mapping[str, Any]) -> dict[str, Any]:
        connection.execute('UPDATE assistant_requests SET result=? WHERE conversation_id=? AND request_id=?',
                           (store.canonical(dict(result)), conversation_id, request_id))
        return dict(result)

    def _refuse(self, conversation_id: str, request_id: str, error: Exception) -> None:
        self._finish_now(conversation_id, request_id,
                         {'status': 'refused', 'error': type(error).__name__, 'detail': _clip(str(error), 300)})

    def _finish_now(self, conversation_id: str, request_id: str, result: Mapping[str, Any]) -> dict[str, Any]:
        with self._tx() as connection:
            return self._finish(connection, conversation_id, request_id, result)

    # ----- recovery ----------------------------------------------------------

    def recover(self) -> list[dict[str, Any]]:
        """Mark interrupted attempts uncertain and restore user events whose intent was already recorded."""
        with self._tx() as connection:
            interrupted = store.recover(connection, self.clock())
            for attempt in interrupted:
                conversation = self._conversation_in(connection, attempt['conversation_id'])
                self._insert_event(connection, conversation, 'attempt_uncertain', 'service', reply_to=attempt['trigger_event_id'],
                                   payload={'attempt_id': attempt['attempt_id'], 'attempt_kind': attempt['kind'],
                                            'operation_id': attempt['operation_id']}, status='uncertain')
            for row in connection.execute("SELECT event_id,payload FROM assistant_events WHERE kind='backing_reply' AND status='applying'").fetchall():
                payload = json.loads(row['payload']) | {'recovery': 'restart while applying changes; check applied records'}
                self._update_event(connection, row['event_id'], 'unconfirmed', payload)
            orphans = connection.execute(
                "SELECT * FROM user_intents WHERE source_ref LIKE 'assistant:%' ORDER BY created_at").fetchall()
            for intent in orphans:
                parts = intent['source_ref'].split(':')
                if len(parts) != 3 or connection.execute('SELECT 1 FROM assistant_events WHERE event_id=?', (parts[2],)).fetchone():
                    continue
                try:
                    conversation = self._conversation_in(connection, parts[1])
                except KeyError:
                    continue
                conversation = self._advance_basis(connection, conversation)
                self._insert_event(connection, conversation, 'user_text', 'user', text=intent['text'],
                                   principal_id=intent['principal_id'], event_id=parts[2], status='uncertain',
                                   payload={'intent_id': intent['intent_id'], 'recovered': True,
                                            'mandate_revision': intent['mandate_revision'],
                                            'detail': 'restart after the intent was recorded; it was not routed'})
        return interrupted

    # ----- conversation ------------------------------------------------------

    @staticmethod
    def _authorize(principal: UserPrincipal, conversation: Mapping[str, Any]) -> None:
        if not isinstance(principal, UserPrincipal) or principal.authenticated is not True:
            raise AuthenticationRequired('authenticated user required')
        if conversation['scope'] not in principal.scopes or principal.principal_id != conversation['principal_id']:
            raise ScopeDenied(conversation['scope'])

    def open_conversation(self, principal: UserPrincipal, scope: str, conversation_id: str | None = None) -> dict[str, Any]:
        TeamRuntime._require_user(principal, scope)
        conversation_id = conversation_id or _id('conversation')
        if not isinstance(conversation_id, str) or not conversation_id or ':' in conversation_id or len(conversation_id) > 200:
            raise ValueError('conversation_id must be a nonempty string without colons')
        with self._tx() as connection:
            row = connection.execute('SELECT * FROM assistant_conversations WHERE conversation_id=?',
                                     (conversation_id,)).fetchone()
            if row is None:
                now = self.clock()
                connection.execute('INSERT INTO assistant_conversations VALUES (?,?,?,0,NULL,NULL,?,?)',
                                   (conversation_id, scope, principal.principal_id, now, now))
        conversation = self.conversation(conversation_id)
        self._authorize(principal, conversation)
        return conversation

    def conversation(self, conversation_id: str) -> dict[str, Any]:
        row = self._row('SELECT * FROM assistant_conversations WHERE conversation_id=?', (conversation_id,))
        if row is None:
            raise KeyError(conversation_id)
        binding = self._binding(conversation_id, row['recipient_target_id'], row['recipient_generation'])
        row['recipient'] = HOME if row['recipient_target_id'] is None else {
            'target_id': row['recipient_target_id'], 'generation': row['recipient_generation'],
            'binding': binding['binding'] if binding else None, 'binding_status': binding['status'] if binding else 'missing'}
        return row

    def events(self, conversation_id: str, after_seq: int = 0, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        rows = self._rows('SELECT * FROM assistant_events WHERE conversation_id=? AND seq>? ORDER BY seq LIMIT ?',
                          (conversation_id, after_seq, limit))
        return [row | {'payload': json.loads(row['payload'])} for row in rows]

    def user_text(self, principal: UserPrincipal, conversation_id: str, text: str, request_id: str, *,
                  modality: str = 'text', expected_recipient=None,
                  expected_generation=None, _observe_only=False) -> dict[str, Any]:
        """Record the user's own words and route them to the current recipient."""
        conversation = self.conversation(conversation_id)
        self._authorize(principal, conversation)
        if not isinstance(text, str) or not text.strip() or len(text) > 8000:
            raise ValueError('text must be nonempty and at most 8000 characters')
        if modality not in MODALITIES:
            raise ValueError('modality must be text or voice_transcript')
        replay = self._claim(conversation_id, request_id, 'user_text',
                             {'text': text, 'modality': modality, 'principal': principal.principal_id,
                              'expected_recipient': expected_recipient, 'expected_generation': expected_generation,
                              'observe_only': _observe_only})
        if replay is not None:
            return replay
        event_id = _id('ae')
        with self._tx() as connection:
            current = self.conversation(conversation_id)
            if expected_recipient is not None and store.canonical(current['recipient']) != store.canonical(expected_recipient):
                raise StaleRevision('Captured conversation recipient changed')
            if expected_generation is not None and (current['recipient_generation'] or 0) != expected_generation:
                raise StaleRevision('Captured recipient generation changed')
            intent = self.runtime._record_user_intent_in(connection, principal, current['scope'], text,
                                                         f'assistant:{conversation_id}:{event_id}')
            conversation = self._advance_basis(connection, self._conversation_in(connection, conversation_id))
            event = self._insert_event(connection, conversation, 'user_text', 'user', text=text,
                                       principal_id=principal.principal_id, event_id=event_id,
                                       payload={'modality': modality, 'intent_id': intent['intent_id'],
                                                'mandate_revision': intent['mandate_revision'], 'request_id': request_id})
            self._finish(connection, conversation_id, request_id, {'status': 'in_progress', 'event_id': event_id})
        if _observe_only:
            return self._finish_now(conversation_id, request_id,
                                    {'status': 'observed', 'event_id': event_id, 'dispatched': False})
        if conversation['recipient_target_id'] is None:
            return self._run_backing(principal, conversation_id, event, request_id, user_authority=True)
        return self._submit_to_worker(conversation_id, event, request_id)

    def observe_user_text(self, principal, conversation_id, text, request_id, *,
                          modality='voice_transcript', recipient=None, expected_generation=None):
        return self.user_text(principal, conversation_id, text, request_id, modality=modality,
                              expected_recipient=recipient, expected_generation=expected_generation,
                              _observe_only=True)

    def consider(self, principal: UserPrincipal, conversation_id: str, note: str, request_id: str) -> dict[str, Any]:
        """Run a home turn triggered by evidence (not by the user); it cannot change user authority."""
        conversation = self.conversation(conversation_id)
        self._authorize(principal, conversation)
        replay = self._claim(conversation_id, request_id, 'consider', {'note': note})
        if replay is not None:
            return replay
        if conversation['recipient_target_id'] is not None:
            return self._finish_now(conversation_id, request_id,
                                    {'status': 'deferred', 'detail': 'a worker is the current recipient'})
        with self._tx() as connection:
            conversation = self._conversation_in(connection, conversation_id)
            event = self._insert_event(connection, conversation, 'service_trigger', 'service', text=_clip(note),
                                       payload={'request_id': request_id})
            self._finish(connection, conversation_id, request_id, {'status': 'in_progress', 'event_id': event['event_id']})
        return self._run_backing(principal, conversation_id, event, request_id, user_authority=False)

    def retry_backing(self, principal: UserPrincipal, conversation_id: str, trigger_event_id: str,
                      request_id: str) -> dict[str, Any]:
        """Explicitly retry a user turn whose backing attempt failed or became uncertain, if it is still current."""
        conversation = self.conversation(conversation_id)
        self._authorize(principal, conversation)
        replay = self._claim(conversation_id, request_id, 'retry_backing', {'trigger_event_id': trigger_event_id})
        if replay is not None:
            return replay
        event = self._event(conversation_id, trigger_event_id)
        if (event['kind'] != 'user_text' or event['basis_revision'] != conversation['basis_revision']
                or conversation['recipient_target_id'] is not None or event['recipient_target_id'] is not None):
            return self._finish_now(conversation_id, request_id,
                                    {'status': 'refused', 'detail': 'turn is no longer the current home turn'})
        if self._row("SELECT 1 FROM assistant_attempts WHERE trigger_event_id=? AND status IN ('running','completed')",
                     (trigger_event_id,)):
            return self._finish_now(conversation_id, request_id, {'status': 'refused', 'detail': 'turn already answered'})
        return self._run_backing(principal, conversation_id, event, request_id, user_authority=True)

    # ----- backing reasoning -------------------------------------------------

    def _evidence_basis(self, connection, conversation):
        terminal = connection.execute("SELECT coalesce(max(seq),0) FROM assistant_events WHERE conversation_id=? "
            "AND kind IN ('worker_result','worker_blocked','worker_question')", (conversation['conversation_id'],)).fetchone()[0]
        source = connection.execute("SELECT coalesce(max(rowid),0) FROM source_events WHERE scope=? "
            "AND source_id NOT LIKE 'worker:%' AND source_id NOT LIKE 'assistant-worker:%'", (conversation['scope'],)).fetchone()[0]
        health = tuple(tuple(row) for row in connection.execute(
            "SELECT source_id,last_error FROM source_monitor_status WHERE scope=? "
            "AND source_id NOT LIKE 'worker:%' AND source_id NOT LIKE 'assistant-worker:%' ORDER BY source_id", (conversation['scope'],)))
        return terminal, source, health

    def _run_backing(self, principal: UserPrincipal, conversation_id: str, trigger: Mapping[str, Any],
                     request_id: str, *, user_authority: bool) -> dict[str, Any]:
        result = self._run_backing_once(principal, conversation_id, trigger, request_id, user_authority=user_authority)
        if result.get('stale_reasons') == ['new evidence arrived during inference']:
            return self._run_backing_once(principal, conversation_id, trigger, request_id, user_authority=user_authority)
        return result

    def _run_backing_once(self, principal, conversation_id, trigger, request_id, *, user_authority):
        attempt_id = _id('attempt')
        with self._tx() as connection:
            conversation = self._conversation_in(connection, conversation_id)
            mandate = self._mandate_in(connection, conversation['scope'])
            evidence_basis = self._evidence_basis(connection, conversation)
            if trigger['basis_revision'] != conversation['basis_revision'] or conversation['recipient_target_id'] is not None:
                return self._finish(connection, conversation_id, request_id,
                    {'status': 'stale', 'event_id': trigger['event_id'], 'deliverable': False,
                     'detail': 'Trigger was superseded before reasoning admission'})
            now = self.clock()
            connection.execute(
                "INSERT INTO assistant_attempts VALUES (?,?,'backing',?,?,?,NULL,NULL,?,'running',NULL,NULL,?,?)",
                (attempt_id, conversation_id, trigger['event_id'], conversation['basis_revision'], mandate,
                 f'assistant-backing:{attempt_id}', now, now))
        context = self.context_for(conversation_id, principal, trigger_event_id=trigger['event_id'])
        turn = AssistantTurn(conversation_id, conversation['scope'], context['trigger'], conversation['basis_revision'],
                             mandate, user_authority, context,
                             lambda name, arguments: self.tools.call(name, {'scope': conversation['scope'], **dict(arguments)}, principal),
                             tuple(self.tools.schemas()))
        try:
            reply = decode_reply(self.provider.respond(turn))
        except Exception as error:
            with self._tx() as connection:
                connection.execute("UPDATE assistant_attempts SET status='failed',detail=?,updated_at=? WHERE attempt_id=?",
                                    (f'{type(error).__name__}: {_clip(str(error), 300)}', self.clock(), attempt_id))
                conversation = self._conversation_in(connection, conversation_id)
                failed = self._insert_event(connection, conversation, 'backing_failed', 'service', reply_to=trigger['event_id'],
                                            payload={'attempt_id': attempt_id, 'error_type': type(error).__name__,
                                                     'detail': _clip(str(error), 300)}, status='failed')
                return self._finish(connection, conversation_id, request_id,
                                    {'status': 'failed', 'event_id': trigger['event_id'], 'attempt_id': attempt_id,
                                     'failure_event_id': failed['event_id'], 'deliverable': False,
                                     'detail': 'no backing reply was produced; nothing was retried'})
        with self.runtime.lock:
            with self._tx() as connection:
                conversation = self._conversation_in(connection, conversation_id)
                reasons = []
                if conversation['basis_revision'] != turn.basis_revision:
                    reasons.append('conversation advanced during inference (new user turn, correction or recipient change)')
                if conversation['recipient_target_id'] is not None:
                    reasons.append('recipient is no longer home')
                if self._mandate_in(connection, conversation['scope']) != mandate:
                    reasons.append('scope decisions or commitments changed during inference')
                if self._evidence_basis(connection, conversation) != evidence_basis:
                    reasons.append('new evidence arrived during inference')
                stale = bool(reasons)
                payload = {'attempt_id': attempt_id, 'proposed_changes': reply['changes'],
                           'evidence_refs': reply['evidence_refs'], 'stale_reasons': reasons,
                           'answered_basis_revision': turn.basis_revision, 'answered_mandate_revision': mandate,
                           'user_authority': user_authority, 'context_window': context['context_window'], 'attention': reply['attention'],
                           'provider_identity': getattr(self.provider, 'last_run', None)}
                reply_event = self._insert_event(connection, conversation, 'backing_reply', HOME, text=reply['reply'],
                                                 reply_to=trigger['event_id'], payload=payload,
                                                 status='stale' if stale else 'applying', recipient=(None, None))
                connection.execute('UPDATE assistant_attempts SET status=?,result_event_id=?,updated_at=? WHERE attempt_id=?',
                                   ('stale' if stale else 'completed', reply_event['event_id'], self.clock(), attempt_id))
            if stale:
                for change in reply['changes']:
                    if change['kind'] == 'correction':
                        self.runtime.propose_decision(
                            conversation['scope'],
                            DecisionProposal(change['key'], change['value'], f"assistant:{conversation_id}:{reply_event['event_id']}",
                                             change['expected_revision']),
                            'assistant-home', status='stale')
                return self._finish_now(conversation_id, request_id, {
                    'status': 'stale', 'event_id': trigger['event_id'], 'reply_event_id': reply_event['event_id'],
                    'reply': reply['reply'], 'deliverable': False, 'stale_reasons': reasons, 'applied': [], 'rejected': []})
            applied, rejected, proposed = self._apply_changes(principal, conversation, trigger, reply_event['event_id'],
                                                              reply['changes'], user_authority)
            action_result = None
            if reply['action'] is not None:
                if not user_authority or self.action_handler is None or rejected:
                    rejected.append({'kind': 'action', 'error': 'NotAuthorized'})
                else:
                    try:
                        action_result = self.action_handler(principal, conversation, trigger, reply['action'])
                    except Exception as error:
                        rejected.append({'kind': 'action', 'error': type(error).__name__})
            status = 'current' if not rejected else 'unconfirmed'
            with self._tx() as connection:
                self._update_event(connection, reply_event['event_id'], status,
                                   payload | {'applied': applied, 'rejected': rejected, 'proposed': proposed, 'action_result': action_result,
                                          'published_mandate_revision': self._mandate_in(connection, conversation['scope'])})
                return self._finish(connection, conversation_id, request_id, {
                    'status': 'answered' if status == 'current' else 'unconfirmed', 'event_id': trigger['event_id'],
                    'reply_event_id': reply_event['event_id'], 'reply': reply['reply'], 'deliverable': status == 'current',
                    'applied': applied, 'rejected': rejected, 'proposed': proposed, 'attention': reply['attention'],
                    'action_result': action_result})

    def _apply_changes(self, principal, conversation, trigger, reply_event_id, changes, user_authority):
        applied, rejected, proposed = [], [], []
        scope = conversation['scope']
        for index, change in enumerate(changes):
            ref = f"assistant:{conversation['conversation_id']}:{reply_event_id}:{index}"
            attribution = {'user_event_id': trigger['event_id'] if user_authority else None, 'source_ref': ref}
            if not user_authority and change['kind'] != 'flag_commitment':
                if change['kind'] == 'correction':
                    proposal_id = self.runtime.propose_decision(
                        scope, DecisionProposal(change['key'], change['value'], ref, change['expected_revision']),
                        'assistant-home')
                    proposed.append({**change, **attribution, 'proposal_id': proposal_id})
                else:
                    rejected.append({**change, **attribution, 'error': 'NotAuthorized',
                                     'detail': 'evidence-triggered turns cannot change commitments'})
                continue
            try:
                if change['kind'] == 'commitment':
                    record = self.runtime.add_commitment(principal, scope, change['text'], ref)
                elif change['kind'] == 'correction':
                    record = self.runtime.admit_correction(principal, scope, change['key'], change['value'], ref,
                                                           expected_revision=change['expected_revision'])
                elif change['kind'] == 'revise_commitment':
                    self._commitment_in_scope(change['commitment_id'], scope)
                    record = self.runtime.revise_commitment(principal, change['commitment_id'], change['text'],
                                                            change['expected_revision'], ref)
                elif change['kind'] == 'close_commitment':
                    self._commitment_in_scope(change['commitment_id'], scope)
                    record = self.runtime.close_commitment(principal, change['commitment_id'], change['expected_revision'])
                else:
                    with self._tx() as connection:
                        record = self._flag(connection, conversation['conversation_id'], change['commitment_id'],
                                            change['state'], change['reason'], change['evidence_ref'], reply_event_id)
                applied.append({**change, **attribution, 'record': record})
            except (StaleRevision, KeyError, ScopeDenied, ValueError) as error:
                rejected.append({**change, **attribution, 'error': type(error).__name__, 'detail': _clip(str(error), 300)})
        return applied, rejected, proposed

    def _commitment_in_scope(self, commitment_id: str, scope: str) -> dict[str, Any]:
        row = self._row('SELECT * FROM commitments WHERE commitment_id=? AND scope=?', (commitment_id, scope))
        if row is None:
            raise KeyError(f'commitment {commitment_id} is not in scope')
        return row

    def _flag(self, connection, conversation_id, commitment_id, state, reason, evidence_ref, event_id):
        conversation = self._conversation_in(connection, conversation_id)
        if state not in FLAG_STATES:
            raise ValueError('invalid commitment flag state')
        row = connection.execute("SELECT status FROM commitments WHERE commitment_id=? AND scope=?",
                                 (commitment_id, conversation['scope'])).fetchone()
        if row is None:
            raise KeyError(f'commitment {commitment_id} is not in scope')
        revision = connection.execute('SELECT coalesce(max(revision),0)+1 FROM assistant_commitment_flags WHERE commitment_id=?',
                                      (commitment_id,)).fetchone()[0]
        connection.execute('INSERT INTO assistant_commitment_flags VALUES (?,?,?,?,?,?,?)',
                           (commitment_id, revision, state, reason, evidence_ref, event_id, self.clock()))
        return {'commitment_id': commitment_id, 'flag_revision': revision, 'state': state,
                'commitment_status': row['status']}

    def flag_commitment(self, conversation_id: str, commitment_id: str, state: str, reason: str, evidence_ref: str,
                        request_id: str) -> dict[str, Any]:
        """Mark an open commitment blocked or at risk from evidence; the commitment itself is not changed."""
        replay = self._claim(conversation_id, request_id, 'flag_commitment',
                             [commitment_id, state, reason, evidence_ref])
        if replay is not None:
            return replay
        try:
            with self._tx() as connection:
                conversation = self._conversation_in(connection, conversation_id)
                event = self._insert_event(connection, conversation, 'commitment_flag', 'service', text=_clip(reason),
                                           payload={'commitment_id': commitment_id, 'state': state, 'evidence_ref': evidence_ref})
                record = self._flag(connection, conversation_id, commitment_id, state, reason, evidence_ref, event['event_id'])
                return self._finish(connection, conversation_id, request_id,
                                    {'status': 'flagged', 'event_id': event['event_id'], **record})
        except (KeyError, ValueError) as error:
            self._refuse(conversation_id, request_id, error)
            raise

    # ----- workers -----------------------------------------------------------

    def _binding(self, conversation_id, target_id, generation):
        if target_id is None:
            return None
        row = self._row('SELECT * FROM assistant_bindings WHERE conversation_id=? AND target_id=? AND generation=?',
                        (conversation_id, target_id, generation))
        if row:
            row['binding'] = json.loads(row['binding'])
        return row

    def _inspect(self, binding: Mapping[str, Any]) -> dict[str, Any]:
        if self.gateway is None:
            return {'status': 'unknown', 'detail': 'no worker gateway configured'}
        try:
            observed = dict(self.gateway.inspect(dict(binding)))
        except Exception as error:
            return {'status': 'unknown', 'detail': f'{type(error).__name__}: {_clip(str(error), 300)}'}
        if observed.get('status') == 'live' and store.canonical(observed.get('binding')) != store.canonical(dict(binding)):
            return {'status': 'changed', 'detail': 'live worker identity differs from the captured binding'}
        if observed.get('status') not in {'live', 'gone', 'changed', 'unknown'}:
            return {'status': 'unknown', 'detail': 'gateway returned an unrecognized status'}
        return {'status': observed['status'], 'detail': _clip(str(observed.get('detail', '')), 300),
                **{key: observed[key] for key in ('activity', 'model', 'same_live_process') if key in observed}}

    def select_worker(self, principal: UserPrincipal, conversation_id: str, binding: Mapping[str, Any],
                      request_id: str) -> dict[str, Any]:
        """Make an exact, currently live worker the recipient of following user turns."""
        conversation = self.conversation(conversation_id)
        self._authorize(principal, conversation)
        if not isinstance(binding, Mapping) or not isinstance(binding.get('target_id'), str) or not binding['target_id']:
            raise ValueError('binding must be a JSON object with a target_id')
        exact = store.canonical(dict(binding))
        replay = self._claim(conversation_id, request_id, 'select_worker', json.loads(exact))
        if replay is not None:
            return replay
        observed = self._inspect(binding)
        target = None
        if observed['status'] == 'live':
            try:
                target = self.runtime.register_target(principal, binding['target_id'], conversation['scope'], exact)
            except ScopeDenied:
                observed = {'status': 'unknown', 'detail': 'target is registered in another scope'}
        with self._tx() as connection:
            conversation = self._conversation_in(connection, conversation_id)
            if target is None:
                event = self._insert_event(connection, conversation, 'recipient_unavailable', 'service',
                                           principal_id=principal.principal_id, status='refused',
                                           payload={'binding': json.loads(exact), 'inspection': observed})
                return self._finish(connection, conversation_id, request_id,
                                    {'status': 'unavailable', 'event_id': event['event_id'], 'inspection': observed,
                                     'recipient': HOME if conversation['recipient_target_id'] is None else conversation['recipient_target_id']})
            connection.execute("UPDATE assistant_bindings SET status='fenced' WHERE conversation_id=? AND target_id=? AND generation<>?",
                               (conversation_id, target['target_id'], target['generation']))
            connection.execute('''INSERT INTO assistant_bindings VALUES (?,?,?,?,'active',NULL,NULL,NULL,?)
                                  ON CONFLICT(conversation_id,target_id,generation) DO UPDATE SET status='active' ''',
                               (conversation_id, target['target_id'], target['generation'], exact, self.clock()))
            previous = conversation['recipient_target_id'], conversation['recipient_generation']
            conversation = self._advance_basis(connection, conversation, recipient_target_id=target['target_id'],
                                               recipient_generation=target['generation'])
            event = self._insert_event(connection, conversation, 'recipient_change', 'user', principal_id=principal.principal_id,
                                       payload={'from': HOME if previous[0] is None else {'target_id': previous[0], 'generation': previous[1]},
                                                'to': {'target_id': target['target_id'], 'generation': target['generation']},
                                                'binding': json.loads(exact), 'inspection': observed})
            return self._finish(connection, conversation_id, request_id,
                                {'status': 'selected', 'event_id': event['event_id'], 'target_id': target['target_id'],
                                 'generation': target['generation']})

    def return_home(self, principal: UserPrincipal, conversation_id: str, request_id: str) -> dict[str, Any]:
        """Return the conversation to the home reasoner; the worker binding stays active and its work continues."""
        conversation = self.conversation(conversation_id)
        self._authorize(principal, conversation)
        replay = self._claim(conversation_id, request_id, 'return_home', None)
        if replay is not None:
            return replay
        with self._tx() as connection:
            conversation = self._conversation_in(connection, conversation_id)
            previous = conversation['recipient_target_id'], conversation['recipient_generation']
            conversation = self._advance_basis(connection, conversation, recipient_target_id=None, recipient_generation=None)
            event = self._insert_event(connection, conversation, 'recipient_change', 'user', principal_id=principal.principal_id,
                                       payload={'from': HOME if previous[0] is None else {'target_id': previous[0], 'generation': previous[1]},
                                                'to': HOME})
            return self._finish(connection, conversation_id, request_id, {'status': 'home', 'event_id': event['event_id']})

    def forward_original(self, principal, conversation_id, trigger, request_id):
        with self.runtime.lock:
            conversation = self.conversation(conversation_id)
            self._authorize(principal, conversation)
            original = self._event(conversation_id, trigger['event_id'])
            if original['kind'] != 'user_text' or original['principal_id'] != principal.principal_id:
                raise AuthenticationRequired('original authenticated user event required')
            if self._row("SELECT 1 FROM assistant_events WHERE conversation_id=? AND kind='user_text' AND seq>?",
                         (conversation_id, original['seq'])):
                raise StaleRevision('newer user input supersedes forwarding')
            replay = self._claim(conversation_id, request_id, 'forward_original', original['event_id'])
            if replay is not None:
                return replay
            if conversation['recipient_target_id'] is None:
                raise ValueError('forwarding requires a selected worker')
            with self._tx() as connection:
                event = self._insert_event(connection, conversation, 'user_forward', 'user', text=original['text'],
                    principal_id=principal.principal_id, reply_to=original['event_id'],
                    payload={'original_event_id': original['event_id'], 'intent_id': original['payload']['intent_id']})
            return self._submit_to_worker(conversation_id, event, request_id)

    def _submit_to_worker(self, conversation_id: str, event: Mapping[str, Any], request_id: str) -> dict[str, Any]:
        binding = self._binding(conversation_id, event['recipient_target_id'], event['recipient_generation'])
        reason = None
        if binding is None or binding['status'] != 'active':
            reason = {'status': 'fenced', 'detail': 'captured worker binding is no longer active'}
        else:
            target = self._row('SELECT * FROM targets WHERE target_id=?', (binding['target_id'],))
            if (not target or not target['active'] or target['generation'] != binding['generation']
                    or target['exact_identity'] != store.canonical(binding['binding'])):
                reason = {'status': 'changed', 'detail': 'registered target identity or generation changed'}
            else:
                inspection = self._inspect(binding['binding'])
                if inspection['status'] != 'live':
                    reason = inspection
        attempt_id = _id('attempt')
        operation_id = f"assistant-worker:{event['event_id']}"
        with self._tx() as connection:
            conversation = self._conversation_in(connection, conversation_id)
            if reason is None and (conversation['recipient_target_id'], conversation['recipient_generation']) != (
                    event['recipient_target_id'], event['recipient_generation']):
                reason = {'status': 'changed', 'detail': 'recipient changed before submission'}
            if reason is not None:
                if reason['status'] in {'gone', 'changed'} and binding:
                    connection.execute("UPDATE assistant_bindings SET status='fenced' WHERE conversation_id=? AND target_id=? AND generation=?",
                                       (conversation_id, binding['target_id'], binding['generation']))
                self._update_event(connection, event['event_id'], 'blocked', event['payload'] | {'blocked': reason})
                return self._finish(connection, conversation_id, request_id,
                                    {'status': 'blocked', 'event_id': event['event_id'], 'detail': reason['detail'],
                                     'inspection': reason['status']})
            now = self.clock()
            connection.execute(
                "INSERT INTO assistant_attempts VALUES (?,?,'worker_submit',?,?,?,?,?,?,'running',NULL,NULL,?,?)",
                (attempt_id, conversation_id, event['event_id'], event['basis_revision'],
                 self._mandate_in(connection, conversation['scope']), binding['target_id'], binding['generation'],
                 operation_id, now, now))
        try:
            outcome = dict(self.gateway.submit(dict(binding['binding']), event['text'], operation_id))
            status = outcome.get('status') if outcome.get('status') in {'submitted', 'rejected', 'uncertain'} else 'uncertain'
            detail = _clip(str(outcome.get('detail', '')), 300)
            evidence_ref = outcome.get('evidence_ref') if isinstance(outcome.get('evidence_ref'), str) else None
        except Exception as error:
            status, detail, evidence_ref = 'uncertain', f'{type(error).__name__}: {_clip(str(error), 300)}', None
        with self._tx() as connection:
            connection.execute('UPDATE assistant_attempts SET status=?,detail=?,updated_at=? WHERE attempt_id=?',
                               (status, detail, self.clock(), attempt_id))
            self._update_event(connection, event['event_id'], 'delivery_uncertain' if status == 'uncertain' else status,
                               event['payload'] | {'operation_id': operation_id, 'submit_detail': detail,
                                                   'submit_evidence_ref': evidence_ref})
            return self._finish(connection, conversation_id, request_id,
                                {'status': status, 'event_id': event['event_id'], 'operation_id': operation_id,
                                 'target_id': binding['target_id'], 'generation': binding['generation'], 'detail': detail})

    def poll_workers(self, conversation_id: str) -> list[dict[str, Any]]:
        """Collect new worker output for every active binding; output is stored as evidence, never authored here."""
        conversation = self.conversation(conversation_id)
        results = []
        for binding in self._rows("SELECT * FROM assistant_bindings WHERE conversation_id=? AND status='active'",
                                  (conversation_id,)):
            binding['binding'] = json.loads(binding['binding'])
            results.append(self._poll_one(conversation, binding))
        return results

    def _poll_one(self, conversation, binding) -> dict[str, Any]:
        scope, conversation_id = conversation['scope'], conversation['conversation_id']
        source_id = f"assistant-worker:{conversation_id}:{binding['target_id']}:{binding['generation']}"
        summary = {'target_id': binding['target_id'], 'generation': binding['generation'], 'source_id': source_id}
        cursor = self.runtime.current_cursor(scope, source_id)
        error, fence, accepted, events, new_cursor = None, False, 0, [], cursor
        try:
            if binding['status'] == 'fenced':
                fence = True
                raise RuntimeError('Worker binding is fenced; retained evidence can still be recovered')
            if self.gateway is None:
                raise RuntimeError('no worker gateway configured')
            outcome = dict(self.gateway.poll(dict(binding['binding']), cursor))
            if outcome.get('status') != 'ok':
                fence = outcome.get('status') in {'gone', 'changed'}
                raise RuntimeError(f"worker poll status {outcome.get('status')!r}: {_clip(str(outcome.get('detail', '')), 200)}")
            new_cursor = outcome.get('cursor')
            for item in outcome.get('events') or []:
                if (not isinstance(item, Mapping) or not isinstance(item.get('id'), str) or not item['id']
                        or item.get('kind') not in WORKER_EVENT_KINDS or not isinstance(item.get('text'), str)):
                    raise ValueError('gateway returned an invalid worker event')
                events.append(item)
            if events and (not isinstance(new_cursor, str) or new_cursor == cursor):
                raise ValueError('gateway returned events without advancing its cursor')
            if isinstance(new_cursor, str) and new_cursor != cursor:
                accepted = self.runtime.accept_batch(scope, source_id, cursor, new_cursor, [
                    SourceEvent(f"{source_id}:{item['id']}", item['id'], 1,
                                {'kind': f"worker_{item['kind']}", 'text': item['text'], 'target_id': binding['target_id'],
                                 'generation': binding['generation'], 'in_reply_to': item.get('in_reply_to'),
                                 'tools': [str(name)[:100] for name in item.get('payload', {}).get('tools', [])[:8]]},
                                item.get('evidence_ref') or f"{source_id}:{item['id']}")
                    for item in events])
        except (CursorConflict, IntakeConflict, ValueError, RuntimeError) as failure:
            error = _clip(f'{type(failure).__name__}: {failure}', 300)
            events = []
        except Exception as failure:
            error = _clip(f'{type(failure).__name__}: {failure}', 300)
            events = []
        self.runtime.record_source_poll(scope, source_id, accepted_events=accepted, error=error, observed_at=self.clock())
        retained = self._rows('''SELECT s.* FROM source_events s WHERE s.scope=? AND s.source_id=?
            AND NOT EXISTS (SELECT 1 FROM assistant_events e WHERE e.conversation_id=?
                            AND json_extract(e.payload,'$.source_event_id')=s.event_id)
            ORDER BY s.accepted_at,s.rowid LIMIT 200''', (scope, source_id, conversation_id))
        events = []
        for row in retained:
            payload = json.loads(row['payload'])
            events.append({'id': row['item_id'], 'kind': payload['kind'].removeprefix('worker_'),
                           'text': payload['text'], 'in_reply_to': payload.get('in_reply_to'),
                           'evidence_ref': row['evidence_ref'], 'tools': payload.get('tools', [])})
        stored = []
        with self._tx() as connection:
            seq = connection.execute('SELECT coalesce(max(seq),0) FROM assistant_events WHERE conversation_id=?',
                                     (conversation_id,)).fetchone()[0]
            connection.execute('''UPDATE assistant_bindings SET last_poll_at=?,last_poll_seq=?,last_poll_status=?,status=?
                                  WHERE conversation_id=? AND target_id=? AND generation=?''',
                               (self.clock(), seq, error or 'ok', 'fenced' if fence else 'active', conversation_id,
                                binding['target_id'], binding['generation']))
            current = self._conversation_in(connection, conversation_id)
            for item in events:
                source_event_id = f"{source_id}:{item['id']}"
                if connection.execute("SELECT 1 FROM assistant_events WHERE conversation_id=? AND kind LIKE 'worker_%' AND json_extract(payload,'$.source_event_id')=?",
                                      (conversation_id, source_event_id)).fetchone():
                    continue
                attempt = connection.execute('SELECT trigger_event_id FROM assistant_attempts WHERE operation_id=?',
                                             (item.get('in_reply_to'),)).fetchone() if item.get('in_reply_to') else None
                event = self._insert_event(
                    connection, current, f"worker_{item['kind']}", f"worker:{binding['target_id']}", text=item['text'],
                    reply_to=attempt['trigger_event_id'] if attempt else None,
                    recipient=(binding['target_id'], binding['generation']),
                    status='unacknowledged' if item['kind'] in ATTENTION_KINDS else 'received',
                    payload={'source_event_id': source_event_id, 'worker_event_id': item['id'],
                             'evidence_ref': item.get('evidence_ref') or source_event_id,
                             'in_reply_to': item.get('in_reply_to'), 'tools': item.get('tools', []), 'binding': binding['binding']})
                stored.append(event['event_id'])
        return summary | {'status': 'error' if error else 'ok', 'error': error, 'fenced': fence,
                          'accepted': accepted, 'stored_event_ids': stored, 'cursor': new_cursor if not error else cursor}

    # ----- voice, renditions, acknowledgement ------------------------------------

    def record_voice_utterance(self, conversation_id: str, text: str, request_id: str, *,
                               reply_to: str | None = None, playback: str = 'generated') -> dict[str, Any]:
        """Record speech the voice model produced on its own; it is a statement, not a decision."""
        if playback not in {'generated', 'started', 'completed', 'interrupted', 'failed'}:
            raise ValueError('invalid playback state')
        replay = self._claim(conversation_id, request_id, 'voice_utterance', [text, reply_to, playback])
        if replay is not None:
            return replay
        with self._tx() as connection:
            conversation = self._conversation_in(connection, conversation_id)
            event = self._insert_event(connection, conversation, 'voice_utterance', 'voice', text=text, reply_to=reply_to,
                                       status=playback, payload={'request_id': request_id})
            return self._finish(connection, conversation_id, request_id, {'status': 'recorded', 'event_id': event['event_id']})

    def record_rendition(self, conversation_id: str, reply_event_id: str, text: str, request_id: str) -> dict[str, Any]:
        """Record the generated spoken version of a current backing reply or a worker message."""
        replay = self._claim(conversation_id, request_id, 'rendition', [reply_event_id, text])
        if replay is not None:
            return replay
        try:
            source = self._event(conversation_id, reply_event_id)
            renderable = (source['kind'] == 'backing_reply' and source['status'] == 'current') or source['kind'].startswith('worker_')
            if not renderable:
                raise ValueError(f"cannot render {source['kind']} with status {source['status']} as current speech")
        except (KeyError, ValueError) as error:
            self._refuse(conversation_id, request_id, error)
            raise
        with self._tx() as connection:
            conversation = self._conversation_in(connection, conversation_id)
            if source['kind'] == 'backing_reply':
                published = source['payload'].get('published_mandate_revision',
                                                  source['payload'].get('answered_mandate_revision'))
                if (source['basis_revision'] != conversation['basis_revision']
                        or published != self._mandate_in(connection, conversation['scope'])
                        or conversation['recipient_target_id'] is not None):
                    raise StaleRevision('Reply no longer describes the current conversation')
            else:
                selected = (source['recipient_target_id'], source['recipient_generation']) == (
                    conversation['recipient_target_id'], conversation['recipient_generation'])
                home_notice = (conversation['recipient_target_id'] is None
                               and source['kind'] in {'worker_result', 'worker_blocked', 'worker_question'}
                               and source['status'] == 'unacknowledged'
                               and source['basis_revision'] == conversation['basis_revision'])
                if not selected and not home_notice:
                    raise StaleRevision('Worker speech no longer belongs to current recipient or attention context')
            event = self._insert_event(connection, conversation, 'rendition', 'voice', text=text, reply_to=reply_event_id,
                                       status='generated', payload={'request_id': request_id, 'source_kind': source['kind']})
            return self._finish(connection, conversation_id, request_id, {'status': 'generated', 'event_id': event['event_id']})

    def record_playback(self, conversation_id: str, event_id: str, state: str, request_id: str) -> dict[str, Any]:
        """Advance playback of a rendition or voice utterance; playback is never acknowledgement."""
        replay = self._claim(conversation_id, request_id, 'playback', [event_id, state])
        if replay is not None:
            return replay
        try:
            with self._tx() as connection:
                target = connection.execute('SELECT * FROM assistant_events WHERE event_id=? AND conversation_id=?',
                                            (event_id, conversation_id)).fetchone()
                if target is None or target['kind'] not in {'rendition', 'voice_utterance'}:
                    raise KeyError(event_id)
                if state not in PLAYBACK_NEXT.get(target['status'], set()):
                    raise ValueError(f"playback cannot move from {target['status']} to {state}")
                self._update_event(connection, event_id, state)
                conversation = self._conversation_in(connection, conversation_id)
                event = self._insert_event(connection, conversation, 'playback', 'voice', reply_to=event_id, status=state,
                                           payload={'request_id': request_id})
                return self._finish(connection, conversation_id, request_id, {'status': state, 'event_id': event['event_id']})
        except (KeyError, ValueError) as error:
            self._refuse(conversation_id, request_id, error)
            raise

    def observe_playback(self, conversation_id, event_id, state, request_id):
        if state not in {'started', 'completed', 'interrupted', 'failed'}:
            raise ValueError('Invalid playback observation')
        replay = self._claim(conversation_id, request_id, 'playback_observation', [event_id, state])
        if replay is not None:
            return replay
        with self._tx() as connection:
            target = connection.execute('SELECT * FROM assistant_events WHERE event_id=? AND conversation_id=?',
                                        (event_id, conversation_id)).fetchone()
            if target is None or target['kind'] not in {'rendition', 'voice_utterance'}:
                raise KeyError(event_id)
            violation = state not in PLAYBACK_NEXT.get(target['status'], set())
            if not violation:
                self._update_event(connection, event_id, state)
            conversation = self._conversation_in(connection, conversation_id)
            event = self._insert_event(connection, conversation, 'playback_observation', 'voice',
                reply_to=event_id, status='observed', payload={'observed_state': state,
                'prior_state': target['status'], 'admission_violation': violation, 'request_id': request_id})
            return self._finish(connection, conversation_id, request_id,
                {'status': 'observed', 'event_id': event['event_id'], 'admission_violation': violation})

    def acknowledge(self, principal: UserPrincipal, conversation_id: str, event_id: str, request_id: str) -> dict[str, Any]:
        """Record the user's explicit acknowledgement of a result, notice or reply."""
        conversation = self.conversation(conversation_id)
        self._authorize(principal, conversation)
        replay = self._claim(conversation_id, request_id, 'acknowledge', event_id)
        if replay is not None:
            return replay
        try:
            target = self._event(conversation_id, event_id)
        except KeyError as error:
            self._refuse(conversation_id, request_id, error)
            raise
        with self._tx() as connection:
            conversation = self._conversation_in(connection, conversation_id)
            if target['status'] == 'unacknowledged':
                self._update_event(connection, event_id, 'acknowledged')
            event = self._insert_event(connection, conversation, 'acknowledgment', 'user', reply_to=event_id,
                                       principal_id=principal.principal_id, payload={'request_id': request_id})
            return self._finish(connection, conversation_id, request_id, {'status': 'acknowledged', 'event_id': event['event_id']})

    # ----- bounded context for reasoners -------------------------------------

    def context_for(self, conversation_id: str, principal: UserPrincipal, *, trigger_event_id: str | None = None, include_team_context: bool = True) -> dict[str, Any]:
        conversation = self.conversation(conversation_id)
        self._authorize(principal, conversation)
        scope, now = conversation['scope'], self.clock()

        def compact(event):
            result = {key: event[key] for key in ('seq', 'event_id', 'kind', 'actor', 'status', 'reply_to', 'basis_revision',
                                                 'recipient_target_id', 'recipient_generation', 'created_at')} | {
                'text': _clip(event['text']), 'text_truncated': isinstance(event['text'], str) and len(event['text']) > TEXT_LIMIT}
            if event['kind'] == 'playback_observation':
                payload = event['payload']
                if isinstance(payload, str):
                    payload = json.loads(payload)
                result['observation'] = payload
            if event['kind'].startswith('worker_'):
                payload = event['payload']
                if isinstance(payload, str):
                    payload = json.loads(payload)
                if payload:
                    result['evidence_ref'] = payload.get('evidence_ref')
                    result['tools'] = payload.get('tools', [])
            return result

        recent = [compact(row) for row in self._rows(
            "SELECT * FROM assistant_events WHERE conversation_id=? AND kind NOT IN ('playback') ORDER BY seq DESC LIMIT ?",
            (conversation_id, self.recent_limit))][::-1]
        total_events = self._row('SELECT count(*) AS n FROM assistant_events WHERE conversation_id=?', (conversation_id,))['n']
        trigger = None
        if trigger_event_id:
            event = self._event(conversation_id, trigger_event_id)
            trigger = compact(event) | {'modality': event['payload'].get('modality'), 'principal_id': event['principal_id']}
        workers = []
        for binding in self._rows('SELECT * FROM assistant_bindings WHERE conversation_id=? ORDER BY created_at', (conversation_id,)):
            pending = self._rows(
                '''SELECT a.operation_id,a.status,a.trigger_event_id,a.updated_at,
                          (SELECT seq FROM assistant_events t WHERE t.event_id=a.trigger_event_id) AS trigger_seq
                   FROM assistant_attempts a
                   WHERE a.conversation_id=? AND a.kind='worker_submit' AND a.recipient_target_id=? AND a.recipient_generation=?
                     AND a.status IN ('submitted','uncertain','running')
                     AND NOT EXISTS (SELECT 1 FROM assistant_events e WHERE e.conversation_id=a.conversation_id
                                     AND e.kind IN ('worker_reply','worker_result','worker_blocked','worker_question')
                                     AND json_extract(e.payload,'$.in_reply_to')=a.operation_id)
                   ORDER BY a.created_at DESC LIMIT 8''', (conversation_id, binding['target_id'], binding['generation']))
            exchange = [compact(row) for row in self._rows(
                '''SELECT * FROM assistant_events WHERE conversation_id=? AND recipient_target_id=? AND recipient_generation=?
                   AND kind IN ('user_text','user_forward','worker_reply','worker_progress','worker_result','worker_blocked','worker_question','rendition')
                   ORDER BY seq DESC LIMIT 12''', (conversation_id, binding['target_id'], binding['generation']))][::-1]
            workers.append({
                'target_id': binding['target_id'], 'generation': binding['generation'], 'status': binding['status'],
                'binding': json.loads(binding['binding']), 'last_poll_at': binding['last_poll_at'],
                'inspection': self._inspect(json.loads(binding['binding'])),
                'last_poll_status': binding['last_poll_status'], 'awaiting_reply': pending, 'recent_exchange': exchange,
                # A submission after the last poll (or a failing poll) means the worker may already have replied.
                'updates_possibly_unretrieved': any((binding['last_poll_seq'] or 0) < item['trigger_seq'] for item in pending)
                    or binding['last_poll_status'] not in (None, 'ok'),
            })
        sources = []
        for row in self.runtime.source_statuses(scope)[:32]:
            age = None if row['last_success_at'] is None else round(now - row['last_success_at'], 1)
            sources.append({'source_id': row['source_id'], 'last_poll_at': row['last_poll_at'],
                            'last_success_at': row['last_success_at'], 'success_age_seconds': age,
                            'last_error': _clip(row['last_error'], 300), 'polling_state': row.get('polling_state', 'unknown'),
                            'fresh': row.get('polling_state') != 'retired' and row['last_error'] is None and age is not None and age <= self.source_freshness_seconds})
        flags = self._rows(
            '''SELECT f.* FROM assistant_commitment_flags f JOIN commitments c ON c.commitment_id=f.commitment_id
               WHERE c.scope=? AND c.status='open' AND f.revision=(SELECT max(revision) FROM assistant_commitment_flags
                                                                    WHERE commitment_id=f.commitment_id) AND f.state<>'clear'
               LIMIT 16''', (scope,))
        uncertain = self._rows(
            '''SELECT attempt_id,kind,trigger_event_id,operation_id,status,detail,updated_at FROM assistant_attempts
               WHERE conversation_id=? AND status IN ('uncertain','failed') ORDER BY updated_at DESC LIMIT 8''', (conversation_id,))
        unacknowledged = [compact(row | {'payload': None}) for row in self._rows(
            "SELECT * FROM assistant_events WHERE conversation_id=? AND status='unacknowledged' ORDER BY seq DESC LIMIT 8",
            (conversation_id,))]
        team = self.tools.call('team_context', {'scope': scope}, principal) if include_team_context else None
        context = {
            'conversation': {'conversation_id': conversation_id, 'scope': scope, 'basis_revision': conversation['basis_revision'],
                             'recipient': conversation['recipient'] if conversation['recipient'] == HOME else {
                                 key: conversation['recipient'][key] for key in ('target_id', 'generation', 'binding_status')}},
            'trigger': trigger,
            'recent_events': recent,
            'workers': workers,
            'commitment_flags': flags,
            'uncertain_attempts': uncertain,
            'unacknowledged': unacknowledged,
            'source_health': sources,
            'team_context': team,
            'context_window': {'recent_events': {'total': total_events, 'included': len(recent)}},
            'semantics': {
                'rendition_status': 'generated means produced for speech, not heard; completed/interrupted are playback observations',
                'acknowledged': 'only an explicit user acknowledgment event',
                'worker_text': 'worker output is that worker\'s claim, not verified fact',
                'voice_utterance': 'speech the voice model produced on its own; reconcile or correct, never treat as authority'},
        }
        if include_team_context and self.context_enricher:
            context['host'] = self.context_enricher(scope)
        while len(store.canonical(context).encode()) > self.context_bytes and context['recent_events']:
            context['recent_events'].pop(0)
            context['context_window']['recent_events']['included'] = len(context['recent_events'])
            context['context_window']['recent_events']['trimmed_for_budget'] = True
        return context
