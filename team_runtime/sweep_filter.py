from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Iterable, Mapping


NOISE_CATEGORIES = {'CATEGORY_PROMOTIONS', 'CATEGORY_SOCIAL', 'CATEGORY_UPDATES', 'CATEGORY_FORUMS'}
NO_REPLY = re.compile(r'\b(?:no[.-]?reply|notifications?)\b', re.I)
SLACK_BOT = re.compile(r'\[BOT\]|slack-bots\.com|\bbot_id\b', re.I)
SLACK_AUTHOR = re.compile(r'(?:^From:|^=== Message from)\s*([^\n]+)', re.I | re.M)
SLACK_SYSTEM_SUBTYPES = {'bot_message', 'channel_join', 'channel_leave', 'channel_archive', 'channel_unarchive'}


@dataclass(frozen=True)
class FilteredEvents:
    kept: tuple[Mapping[str, Any], ...]
    filtered: tuple[Mapping[str, Any], ...]
    reasons: Mapping[str, int]


def _gmail_noise(payload: Mapping[str, Any], self_emails: set[str]) -> str | None:
    messages = payload.get('messages')
    if not isinstance(messages, list) or not messages:
        return None
    noisy = []
    for message in messages:
        if not isinstance(message, dict):
            return None
        labels = set(message.get('labels', ()))
        sender = str(message.get('from_', '')).lower()
        if labels & NOISE_CATEGORIES:
            noisy.append('gmail_category')
        elif NO_REPLY.search(sender):
            noisy.append('gmail_notification')
        elif any(email in sender for email in self_emails):
            noisy.append('gmail_self_sent')
        else:
            return None
    return noisy[0]


def _drive_ids(payload: Mapping[str, Any]) -> tuple[str, ...]:
    documents = payload.get('documents')
    if not isinstance(documents, list):
        return ()
    return tuple(str(item['id']) for item in documents if isinstance(item, dict) and item.get('id'))


def _drive_self_edit(payload: Mapping[str, Any]) -> bool:
    if payload.get('owned_by_me') or payload.get('modified_by_me'):
        return True
    documents = payload.get('documents')
    return bool(documents) and all(isinstance(item, dict) and (
        item.get('owned_by_me') or item.get('modified_by_me') or
        isinstance(item.get('last_modifying_user'), dict) and item['last_modifying_user'].get('is_me')
    ) for item in documents)


def _slack_noise(payload: Mapping[str, Any]) -> str | None:
    if payload.get('subtype') in SLACK_SYSTEM_SUBTYPES:
        return 'slack_system'
    text = json.dumps(payload, ensure_ascii=False)
    authors = SLACK_AUTHOR.findall(text.replace('\\n', '\n'))
    if authors and all(SLACK_BOT.search(author) for author in authors):
        return 'slack_bot'
    if not authors and SLACK_BOT.search(text):
        return 'slack_bot'
    return None


def filter_events(events: Iterable[Mapping[str, Any]], self_emails: Iterable[str] = ()) -> FilteredEvents:
    kept, filtered, reasons = [], [], Counter()
    seen_drive_documents: set[str] = set()
    own = {email.lower() for email in self_emails if email}
    for event in events:
        payload = event.get('payload', {})
        source_id = str(event.get('source_id', ''))
        kind = payload.get('kind') if isinstance(payload, dict) else None
        reason = None
        if kind == 'native_user_text' or kind == 'calendar_evidence' or source_id.startswith('native_user'):
            pass
        elif kind in {'session_evidence', 'session_coverage_gap'} or source_id.startswith('local-') and 'sessions' in source_id:
            reason = 'local_session'
        elif isinstance(payload, dict) and (source_id.endswith('drive') or kind in {'drive_snapshot', 'drive_content_snapshot'}):
            document_ids = _drive_ids(payload)
            if _drive_self_edit(payload):
                reason = 'drive_self_edit'
            elif document_ids and all(item in seen_drive_documents for item in document_ids):
                reason = 'drive_repeat'
            else:
                seen_drive_documents.update(document_ids)
        elif isinstance(payload, dict) and (source_id.endswith('gmail') or str(kind).startswith('gmail_')):
            reason = _gmail_noise(payload, own)
        elif isinstance(payload, dict) and (source_id.startswith('slack-') or str(kind).startswith('slack_')):
            reason = _slack_noise(payload)
        if reason:
            filtered.append(event)
            reasons[reason] += 1
        else:
            kept.append(event)
    return FilteredEvents(tuple(kept), tuple(filtered), dict(sorted(reasons.items())))


def overflow_summary(events: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    return dict(sorted(Counter(str(event['source_id']) for event in events).items()))
