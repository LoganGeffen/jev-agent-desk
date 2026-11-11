from __future__ import annotations

import json
import threading

from .assistant_voice import AssistantVoiceBridge, NativeVoiceObserver, VoiceCoordinationError


class NativeVoiceObservationHost:
    def __init__(self, service, principal, *, conversation_id, backend, controls, thread_id,
                 expected_recipient, fence, epoch, after_sequence):
        self.service, self.principal = service, principal
        self.conversation_id = conversation_id
        self.expected_recipient = json.loads(json.dumps(expected_recipient))
        self.thread_id = thread_id
        self.lock = threading.RLock()
        self.closed = False
        self._basis()
        if not callable(getattr(service, 'observe_user_text', None)):
            raise VoiceCoordinationError('Observation-only native intake is unavailable')
        if controls is None:
            raise VoiceCoordinationError('Guarded native ownership verification is required')
        self.bridge = AssistantVoiceBridge(service, principal, conversation_id,
                                           basis=self._basis, controls=controls)
        connection = self.bridge.attach(fence, mode='native_observer')['connection']
        self.observer = NativeVoiceObserver(self.bridge, backend, connection, thread_id,
                                            epoch=epoch, after_sequence=after_sequence)
        with service.runtime._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS assistant_voice_coverage (
                conversation_id TEXT NOT NULL, epoch TEXT NOT NULL, coverage TEXT NOT NULL,
                PRIMARY KEY(conversation_id, epoch))''')
            if db.execute('SELECT 1 FROM assistant_voice_coverage WHERE conversation_id=? AND epoch=?',
                          (conversation_id, epoch)).fetchone():
                raise VoiceCoordinationError('Subscription epoch already used; require a fresh observed start')
            db.execute('INSERT INTO assistant_voice_coverage VALUES (?,?,?)',
                       (conversation_id, epoch, json.dumps(self.status())))

    def _basis(self):
        conversation = self.service.conversation(self.conversation_id)
        recipient = conversation['recipient']
        if (not isinstance(recipient, dict) or recipient != self.expected_recipient
                or (recipient.get('binding') or {}).get('provider') != 'codex-live'
                or ((recipient.get('binding') or {}).get('target') or {}).get('thread_id') != self.thread_id):
            raise VoiceCoordinationError('Configured exact native worker is not the current recipient')
        return {'recipient': recipient, 'recipient_generation': conversation['recipient_generation'],
                'mandate_revision': self.service.runtime.mandate_revision(conversation['scope'])}

    def status(self):
        with self.lock:
            return {**self.observer.status(), 'conversation_id': self.conversation_id,
                    'closed': self.closed, 'transcript_coverage': 'observed events only',
                    'playback_delivery': 'unknown', 'redispatch': False}

    def _save(self):
        with self.service.runtime._transaction() as db:
            db.execute('UPDATE assistant_voice_coverage SET coverage=? WHERE conversation_id=? AND epoch=?',
                       (json.dumps(self.status()), self.conversation_id, self.observer.epoch))

    def tick(self):
        with self.lock:
            if self.closed:
                return {'observations': [], **self.status()}
            result = self.observer.poll()
            self._save()
            return {**result, **self.status()}

    def close(self):
        with self.lock:
            if not self.closed:
                self.closed = True
                self.observer._fail('Observation host detached; subsequent coverage unknown')
                self.bridge.disconnect(self.observer.connection)
                self._save()
