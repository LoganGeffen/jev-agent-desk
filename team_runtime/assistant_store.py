"""Conversation tables kept inside the TeamRuntime SQLite database.

They hold the ordered account of what was said and attempted in an assistant
conversation. Decisions, commitments, user intents, targets and source events
stay in TeamRuntime's own tables; rows here refer to them by ID.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any


SCHEMA = '''
    CREATE TABLE IF NOT EXISTS assistant_conversations (
        conversation_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        principal_id TEXT NOT NULL,
        basis_revision INTEGER NOT NULL,
        recipient_target_id TEXT,
        recipient_generation INTEGER,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS assistant_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        conversation_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        kind TEXT NOT NULL,
        actor TEXT NOT NULL,
        principal_id TEXT,
        recipient_target_id TEXT,
        recipient_generation INTEGER,
        basis_revision INTEGER NOT NULL,
        reply_to TEXT,
        text TEXT,
        payload TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        FOREIGN KEY (conversation_id) REFERENCES assistant_conversations(conversation_id)
    );
    CREATE INDEX IF NOT EXISTS assistant_events_conversation
        ON assistant_events(conversation_id, seq);
    CREATE TABLE IF NOT EXISTS assistant_requests (
        conversation_id TEXT NOT NULL,
        request_id TEXT NOT NULL,
        operation TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        result TEXT,
        created_at REAL NOT NULL,
        PRIMARY KEY (conversation_id, request_id)
    );
    CREATE TABLE IF NOT EXISTS assistant_attempts (
        attempt_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('backing', 'worker_submit')),
        trigger_event_id TEXT NOT NULL,
        basis_revision INTEGER NOT NULL,
        mandate_revision INTEGER NOT NULL,
        recipient_target_id TEXT,
        recipient_generation INTEGER,
        operation_id TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL CHECK (status IN
            ('running', 'completed', 'stale', 'uncertain', 'failed', 'rejected', 'submitted')),
        result_event_id TEXT,
        detail TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS assistant_bindings (
        conversation_id TEXT NOT NULL,
        target_id TEXT NOT NULL,
        generation INTEGER NOT NULL,
        binding TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('active', 'fenced')),
        last_poll_at REAL,
        last_poll_seq INTEGER,
        last_poll_status TEXT,
        created_at REAL NOT NULL,
        PRIMARY KEY (conversation_id, target_id, generation)
    );
    CREATE TABLE IF NOT EXISTS assistant_commitment_flags (
        commitment_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('blocked', 'at_risk', 'clear')),
        reason TEXT NOT NULL,
        evidence_ref TEXT NOT NULL,
        event_id TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (commitment_id, revision)
    );
'''


def install_schema(connection) -> None:
    connection.executescript(SCHEMA)
    connection.commit()


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def fingerprint(operation: str, arguments: Any) -> str:
    return hashlib.sha256(canonical([operation, arguments]).encode()).hexdigest()


def event_row(row) -> dict[str, Any]:
    item = dict(row)
    item['payload'] = json.loads(item['payload'])
    return item


def recover(connection, now: float) -> list[dict[str, Any]]:
    """Mark in-flight attempts uncertain; nothing is retried automatically."""
    rows = [dict(row) for row in connection.execute(
        "SELECT * FROM assistant_attempts WHERE status='running'").fetchall()]
    connection.execute(
        "UPDATE assistant_attempts SET status='uncertain',detail=?,updated_at=? WHERE status='running'",
        ('service restarted before the attempt outcome was recorded', now))
    return rows
