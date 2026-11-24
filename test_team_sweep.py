from __future__ import annotations

import tempfile
import time
import unittest
import json
from pathlib import Path

from team_runtime.models import RoleContext, RoleResult, SourceEvent
from team_runtime.native_provider import CodexProvider
from team_runtime.runtime import TeamRuntime
from team_runtime.sweep import SweepScheduler
from team_runtime.sweep_filter import filter_events


class CountingProvider:
    def __init__(self):
        self.calls = []
        self.fail = False

    def run_sweep(self, awareness, task_coordination):
        self.calls.append((awareness, task_coordination))
        if self.fail:
            raise RuntimeError('synthetic failure')
        return {
            'awareness': RoleResult('aware', followup_reviewed_refs=tuple(
                item['ref'] for item in awareness.followup_evidence
            )),
            'task_coordination': RoleResult('coordinated'),
        }


class CapturingCodexProvider(CodexProvider):
    def __init__(self):
        super().__init__()
        self.invocations = 0

    def _invoke(self, prompt, schema_value, schema, output, temporary, diagnostic):
        self.invocations += 1
        definitions = schema_value.get('$defs', {})
        def check(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    if key == '$ref':
                        if child.removeprefix('#/$defs/') not in definitions:
                            raise AssertionError(f'unresolved schema reference: {child}')
                    else:
                        check(child)
            elif isinstance(value, list):
                for child in value:
                    check(child)
        check(schema_value)
        output.write_text(json.dumps({
            'awareness': {'summary': 'aware', 'findings': [], 'holes': [], 'followups': [],
                          'followup_reviewed_refs': ['unit'], 'followup_classifications': []},
            'task_coordination': {'summary': 'coordination', 'findings': [], 'holes': [], 'followups': [],
                                  'followup_reviewed_refs': [], 'followup_classifications': []},
        }))


class SweepTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = TeamRuntime(Path(temporary.name) / 'team.sqlite3', pull_forward=False)
        self.addCleanup(self.runtime.close)
        self.provider = CountingProvider()
        self.scheduler = SweepScheduler(
            self.runtime, self.provider, scope='work', interval_seconds=1800,
            max_events=2, max_bytes=196608, self_emails=('me@example.com',),
        )
        self.addCleanup(self.scheduler.close)

    def accept(self, events):
        previous = self.runtime.current_cursor('work', 'source')
        cursor = str(int(previous or 0) + 1)
        self.runtime.accept_batch('work', 'source', previous, cursor, events)

    def next_runs(self):
        with self.runtime.lock:
            return [row[0] for row in self.runtime.connection.execute(
                "select next_run_at from responsibilities order by role"
            )]

    def test_new_events_and_overflow_do_not_pull_sweep_forward(self):
        scheduled = self.next_runs()
        self.accept((SourceEvent('one', 'one', 1, {'text': 'one'}, 'ref:one'),))
        self.assertEqual(self.next_runs(), scheduled)
        due = max(scheduled)
        self.scheduler.run_due(due)
        next_runs = self.next_runs()
        self.accept((SourceEvent('two', 'two', 1, {'text': 'two'}, 'ref:two'),))
        self.assertEqual(self.next_runs(), next_runs)

    def test_one_provider_call_commits_both_roles_and_summarizes_overflow(self):
        self.accept(tuple(SourceEvent(str(i), str(i), 1, {'text': str(i)}, 'ref:' + str(i)) for i in range(4)))
        outcomes = self.scheduler.run_due(max(self.next_runs()))
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(len(outcomes), 2)
        self.assertEqual({task['role'] for task in self.runtime.tasks('work')}, {'awareness', 'task_coordination'})
        for context in self.provider.calls[0]:
            summaries = [item for item in context.pending_events
                         if item.get('payload', {}).get('kind') == 'sweep_overflow_summary']
            self.assertEqual(summaries[0]['payload']['counts_by_source'], {'source': 2})
        self.assertFalse(self.runtime.pending_events('work'))

    def test_codex_sweep_uses_one_combined_schema_call(self):
        provider = CapturingCodexProvider()
        empty = dict(mandate_revision=0, user_intents=(), decisions=(), commitments=(),
                     pending_events=(), findings=(), holes=(), context_window={}, followups=())
        awareness = RoleContext('aware', 'work', 'awareness',
                                followup_evidence=({'ref': 'unit', 'origin_ref': 'origin',
                                                    'closure_eligible': True},), **empty)
        coordination = RoleContext('coordinate', 'work', 'task_coordination',
                                   followup_evidence=(), **empty)
        result = provider.run_sweep(awareness, coordination)
        self.assertEqual(provider.invocations, 1)
        self.assertEqual(set(result), {'awareness', 'task_coordination'})

    def test_everything_filtered_makes_no_provider_call(self):
        self.accept((SourceEvent('noise', 'noise', 1, {
            'kind': 'session_evidence', 'session_id': 's', 'text': 'raw chatter'
        }, 'session:noise'),))
        self.scheduler.run_due(max(self.next_runs()))
        self.assertEqual(self.provider.calls, [])
        self.assertFalse(self.runtime.pending_events('work'))

    def test_failed_sweep_with_backlog_keeps_next_interval(self):
        self.provider.fail = True
        self.accept(tuple(SourceEvent(str(i), str(i), 1, {'text': str(i)}, 'ref:' + str(i)) for i in range(3)))
        due = max(self.next_runs())
        self.scheduler.run_due(due)
        self.assertEqual(self.next_runs(), [due + 1800, due + 1800])
        self.assertEqual(len(self.runtime.pending_events('work')), 3)


class FilterRuleTests(unittest.TestCase):
    @staticmethod
    def event(event_id, source_id, payload):
        return {'event_id': event_id, 'source_id': source_id, 'payload': payload}

    def test_local_sessions_are_dropped(self):
        result = filter_events((self.event('1', 'local-work-sessions', {'kind': 'session_evidence'}),))
        self.assertEqual(result.reasons, {'local_session': 1})

    def test_drive_self_edits_and_repeated_documents_are_dropped(self):
        events = (
            self.event('self', 'work-drive', {'kind': 'drive_content_snapshot', 'documents': [
                {'id': 'mine', 'last_modifying_user': {'is_me': True}}]}),
            self.event('new', 'work-drive', {'kind': 'drive_content_snapshot', 'documents': [{'id': 'doc'}]}),
            self.event('repeat', 'work-drive', {'kind': 'drive_content_snapshot', 'documents': [{'id': 'doc'}]}),
        )
        result = filter_events(events)
        self.assertEqual([event['event_id'] for event in result.kept], ['new'])
        self.assertEqual(result.reasons, {'drive_repeat': 1, 'drive_self_edit': 1})

    def test_gmail_categories_notifications_and_self_sent_are_dropped(self):
        events = (
            self.event('category', 'work-gmail', {'kind': 'gmail_content_snapshot', 'messages': [
                {'labels': ['CATEGORY_PROMOTIONS'], 'from_': 'shop@example.com'}]}),
            self.event('notice', 'work-gmail', {'kind': 'gmail_content_snapshot', 'messages': [
                {'labels': ['INBOX'], 'from_': 'no-reply@example.com'}]}),
            self.event('self', 'work-gmail', {'kind': 'gmail_content_snapshot', 'messages': [
                {'labels': ['SENT'], 'from_': 'Me <me@example.com>'}]}),
        )
        result = filter_events(events, ('me@example.com',))
        self.assertEqual(result.reasons, {
            'gmail_category': 1, 'gmail_notification': 1, 'gmail_self_sent': 1,
        })

    def test_slack_bots_are_dropped(self):
        result = filter_events((self.event('bot', 'slack-updates', {
            'kind': 'slack_content_snapshot', 'messages': {'text': 'GitHub [BOT] slack-bots.com'}
        }),))
        self.assertEqual(result.reasons, {'slack_bot': 1})

    def test_slack_system_messages_are_dropped(self):
        result = filter_events((self.event('system', 'slack-updates', {
            'kind': 'slack_content_snapshot', 'subtype': 'channel_join'
        }),))
        self.assertEqual(result.reasons, {'slack_system': 1})

    def test_native_user_and_calendar_events_are_never_filtered(self):
        events = (
            self.event('native', 'native_user_messages', {'kind': 'native_user_text', 'text': '[BOT]'}),
            self.event('calendar', 'connected-calendars', {'kind': 'calendar_evidence', 'modified_by_me': True}),
        )
        self.assertEqual(len(filter_events(events).kept), 2)


if __name__ == '__main__':
    unittest.main()
