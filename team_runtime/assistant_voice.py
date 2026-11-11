from __future__ import annotations

import json
from pathlib import Path
import threading
import uuid

from .voice_switching import request_control


class VoiceCoordinationError(RuntimeError):
    pass


class NativeVoiceControls:
    def __init__(self, socket_path, *, request=request_control):
        self.socket_path = Path(socket_path)
        self.request = request

    def _call(self, action, arguments):
        response = self.request(self.socket_path, action, arguments)
        if response.get('ok') is not True:
            raise VoiceCoordinationError('Voice controller did not confirm the request')
        return response['result']

    def verify(self, fence):
        result = self._call('status', {})
        audio = result.get('audio') or {}
        if (result.get('status') != 'confirmed' or result.get('generation') != fence['generation']
                or audio.get('session_id') != fence['session_id']
                or audio.get('helper_identity') != fence['helper_identity'] or audio.get('uncertain')):
            raise VoiceCoordinationError('Exact media ownership is not confirmed')
        return audio

    def suppress(self, fence, suppressed):
        return self._call('audio_controls', {
            **fence, 'controls': {'speakerSuppressed': suppressed},
        })


def _copy(value):
    return json.loads(json.dumps(value, sort_keys=True, allow_nan=False))


class AssistantVoiceBridge:
    def __init__(self, service, principal, conversation_id, *, basis, controls=None):
        self.service = service
        self.principal = principal
        self.conversation_id = conversation_id
        self.basis = basis
        self.controls = controls
        self.lock = threading.RLock()
        self.connection = None
        self.fence = None
        self.mode = None
        self.recipient = None
        self.replies = {}
        self.renditions = {}
        self.suppressed = True
        self.control_uncertain = False

    def _basis(self):
        value = _copy(self.basis())
        if (not isinstance(value, dict) or set(value) != {
                'recipient', 'recipient_generation', 'mandate_revision'}
                or any(type(value[key]) is not int or value[key] < 0
                       for key in ('recipient_generation', 'mandate_revision'))):
            raise ValueError('Invalid current conversation basis')
        return value

    def _require(self, connection, *, recipient=True):
        if not self.connection or connection != self.connection:
            raise VoiceCoordinationError('Voice connection is no longer current')
        current = self._basis()
        if recipient and (current['recipient'], current['recipient_generation']) != self.recipient:
            raise VoiceCoordinationError('Voice recipient changed; attach the confirmed new recipient')
        return current

    def attach(self, fence, *, mode='application'):
        if (not isinstance(fence, dict) or set(fence) != {'generation', 'session_id', 'helper_identity'}
                or type(fence['generation']) is not int or fence['generation'] < 0
                or any(not isinstance(fence[key], str) or not fence[key]
                       for key in ('session_id', 'helper_identity'))):
            raise ValueError('An exact confirmed media fence is required')
        if mode not in ('application', 'native_observer'):
            raise ValueError('Unknown voice ownership mode')
        with self.lock:
            current = self._basis()
            audio = self.controls.verify(fence) if self.controls else None
            if self.connection:
                self._interrupt_pending('reattach')
            self.connection = str(uuid.uuid4())
            self.fence = _copy(fence)
            self.mode = mode
            self.recipient = current['recipient'], current['recipient_generation']
            self.replies.clear()
            self.renditions.clear()
            self.suppressed = audio['controls']['speakerSuppressed'] if audio else True
            self.control_uncertain = audio is None
            gaps = []
            if mode == 'native_observer':
                gaps.append('Native transcript completeness and playback coverage require host observation')
                if not callable(getattr(self.service, 'observe_user_text', None)):
                    gaps.append('Observation-only native user intake is unavailable; redispatch prohibited')
            return {'connection': self.connection, 'basis': current, 'fence': _copy(self.fence),
                    'speaker_suppressed': self.suppressed, 'controls_verified': audio is not None,
                    'coverage_gaps': gaps,
                    'context': self.service.context_for(self.conversation_id, self.principal)}

    def user_text(self, connection, text, request_id):
        with self.lock:
            current = self._require(connection)
            mode = self.mode
        if mode == 'native_observer':
            observe = getattr(self.service, 'observe_user_text', None)
            if not callable(observe):
                raise VoiceCoordinationError('Native observation-only intake unavailable; no input dispatched')
            return observe(self.principal, self.conversation_id, text, request_id,
                           modality='voice_transcript', recipient=current['recipient'],
                           expected_generation=current['recipient_generation'])
        return self.service.user_text(self.principal, self.conversation_id, text, request_id,
                                      modality='voice_transcript', expected_recipient=current['recipient'],
                                      expected_generation=current['recipient_generation'])

    def backing_reply(self, connection, reply_event_id, *, basis):
        with self.lock:
            current = self._require(connection)
            accepted = _copy(basis)
            if accepted != current:
                raise VoiceCoordinationError('Backing reply is based on superseded context')
            self.replies[reply_event_id] = accepted

    def rendition(self, connection, reply_event_id, text, request_id):
        with self.lock:
            current = self._require(connection)
            if self.replies.get(reply_event_id) != current:
                raise VoiceCoordinationError('Backing reply is missing or stale; do not speak it as current')
            event = self.service.record_rendition(self.conversation_id, reply_event_id, text, request_id)
            identity = event.get('event_id', event.get('id'))
            if not identity:
                raise VoiceCoordinationError('Conversation did not return a rendition identity')
            self.renditions[identity] = {'state': 'generated', 'basis': current}
            return event

    def spontaneous(self, connection, text, request_id):
        with self.lock:
            self._require(connection)
            event = self.service.record_voice_utterance(self.conversation_id, text, request_id,
                                                         playback='generated')
            identity = event.get('event_id', event.get('id'))
            if not identity:
                raise VoiceCoordinationError('Conversation did not return an utterance identity')
            self.renditions[identity] = {'state': 'generated', 'basis': self._basis()}
            return event

    def permit_playback(self, connection, rendition_event_id):
        with self.lock:
            current = self._require(connection)
            item = self.renditions.get(rendition_event_id)
            return bool(item and not self.suppressed and not self.control_uncertain
                        and item['basis'] == current and item['state'] in ('generated', 'started'))

    def playback(self, connection, rendition_event_id, state, request_id):
        if state not in ('started', 'completed', 'interrupted', 'failed'):
            raise ValueError('Playback observation must be started, completed, interrupted or failed')
        with self.lock:
            self._require(connection, recipient=False)
            item = self.renditions.get(rendition_event_id)
            if not item:
                raise VoiceCoordinationError('Unknown rendition for this connection')
            current = self._basis()
            admitted = (not self.suppressed and not self.control_uncertain
                        and item['basis'] == current and item['state'] in ('generated', 'started'))
            violation = state in ('started', 'completed') and (not admitted
                        or (state == 'completed' and item['state'] != 'started'))
            result = self.service.record_playback(self.conversation_id, rendition_event_id, state, request_id)
            if item['state'] not in ('interrupted', 'failed'):
                item['state'] = state
            return {'event': result, 'admission_violation': violation}

    def _interrupt_pending(self, reason):
        for identity, item in self.renditions.items():
            if item['state'] in ('generated', 'started'):
                self.service.record_playback(self.conversation_id, identity, 'interrupted',
                                              f'voice:{self.connection}:{reason}:{identity}')
                item['state'] = 'interrupted'

    def stop_speech(self, connection, request_id):
        with self.lock:
            self._require(connection, recipient=False)
            self.suppressed = True
            self._interrupt_pending(request_id)
            if self.control_uncertain:
                return {'status': 'uncertain', 'speaker_suppressed': True, 'retried': False}
            if not self.controls:
                self.control_uncertain = True
                return {'status': 'uncertain', 'speaker_suppressed': True,
                        'detail': 'Speech admission held; host audio suppression unconfirmed'}
            try:
                result = self.controls.suppress(self.fence, True)
            except Exception as error:
                self.control_uncertain = True
                return {'status': 'uncertain', 'speaker_suppressed': True,
                        'error_class': type(error).__name__}
            self.control_uncertain = False
            return {'status': 'applied', 'speaker_suppressed': True, 'control': result}

    def resume_speech(self, connection):
        with self.lock:
            self._require(connection)
            if self.control_uncertain:
                raise VoiceCoordinationError('Uncertain control must be revalidated by a fresh attachment')
            if not self.controls:
                raise VoiceCoordinationError('Host audio control unavailable')
            try:
                result = self.controls.suppress(self.fence, False)
            except Exception:
                self.control_uncertain = True
                self.suppressed = True
                raise
            self.suppressed = False
            return {'status': 'applied', 'speaker_suppressed': False, 'control': result}

    def disconnect(self, connection):
        with self.lock:
            self._require(connection, recipient=False)
            self.suppressed = True
            self._interrupt_pending('disconnect')
            self.connection = None
            self.fence = None
            self.control_uncertain = True
            return {'status': 'disconnected', 'playback_delivery': 'unknown'}
