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


class OversizedEventTests(unittest.TestCase):
    def test_ledger_sweep_survives_events_previewed_without_payload(self):
        seen = {}
        class Provider:
            last_run_metadata = {'status': 'complete'}
            def run_ledger_sweep(self, payload):
                seen['payload'] = payload
                return {'deltas': [], 'notify': [], 'brief': None}
            def publish(self, *args):
                pass
        with tempfile.TemporaryDirectory() as folder:
            runtime = TeamRuntime(Path(folder) / 'team.db', pull_forward=False)
            runtime.accept_batch('work', 'mail', None, '1', [
                SourceEvent('huge', 'i1', 1, {'text': 'Contract draft ' + 'x' * 30000}, 'mail:huge')])
            scheduler = SweepScheduler(runtime, Provider(), scope='work', interval_seconds=1800,
                                       max_events=64, max_bytes=196608, ledger=True)
            outcomes = scheduler.run_due(time.time() + 1801)
            self.assertNotIn('failed', [item['status'] for item in outcomes])
            item = seen['payload']['new_items'][0]
            self.assertTrue(item['payload']['content_omitted'])
            self.assertIn('Contract draft', json.dumps(item['payload']['preview']))
            scheduler.close(); runtime.close()

    def test_logan_session_activity_can_close_a_loop_and_mail_refs_are_item_level(self):
        from team_runtime.loops import apply_deltas, list_loops
        seen = {}
        class Provider:
            last_run_metadata = {'status': 'complete'}
            def run_ledger_sweep(self, payload):
                seen['payload'] = payload
                loop = payload['open_loops']['loops'][0]
                activity = next(item for item in payload['new_items'] if item['source_id'] == 'logan-session-activity')
                return {'deltas': [{'action': 'close', 'loop_id': loop['loop_id'], 'expected_revision': loop['revision'],
                                    'kind': None, 'title': None, 'counterpart': None, 'due_at': None, 'status': 'done',
                                    'priority': None, 'evidence_refs': [activity['evidence_ref']],
                                    'reason': 'Logan sent the package to Manny'}], 'notify': [], 'brief': None}
            def publish(self, *args):
                pass
        def turn(index, role, text):
            return SourceEvent(f'turn-{index}', f'claude:s1:{index}', 1, {
                'kind': 'session_evidence', 'session_id': 's1', 'project': '/home/logan/projects/cannamatrix',
                'role': role, 'text': text, 'timestamp': f'2026-12-08T10:0{index}:00Z'}, f'/s1.jsonl#byte={index}')
        with tempfile.TemporaryDirectory() as folder:
            runtime = TeamRuntime(Path(folder) / 'team.db', pull_forward=False)
            now = time.time()
            apply_deltas(runtime.connection, 'work', [{
                'action': 'open', 'loop_id': None, 'expected_revision': None, 'kind': 'owed_by_logan',
                'title': 'Send GeneCAD package', 'counterpart': 'Sam', 'due_at': None, 'status': 'open',
                'priority': 'now', 'evidence_refs': ['mail:old'], 'reason': 'asked'}], {'mail:old'}, now=now)
            runtime.connection.commit()
            runtime.accept_batch('work', 'local-work-sessions', None, '1', [
                turn(1, 'user', 'Send the GeneCAD package to Manny'),
                turn(2, 'user', '<system-reminder>injected</system-reminder>'),
                turn(3, 'assistant', 'Sent the GeneCAD package to Manny.')])
            runtime.accept_batch('work', 'work-gmail', None, '1', [SourceEvent('mail', 'snapshot', 1, {
                'kind': 'gmail_content_snapshot', 'messages': [{'id': 'm1', 'from_': 'Sam <sam@lab.org>'}]},
                'gmail:work-gmail')])
            scheduler = SweepScheduler(runtime, Provider(), scope='work', interval_seconds=1800,
                                       max_events=64, max_bytes=196608, ledger=True)
            outcomes = scheduler.run_due(now + 1801)
            self.assertNotIn('failed', [item['status'] for item in outcomes])
            items = seen['payload']['new_items']
            activity = [item for item in items if item['source_id'] == 'logan-session-activity']
            self.assertEqual(len(activity), 1)
            self.assertEqual(activity[0]['payload']['logan_asked'], ['Send the GeneCAD package to Manny'])
            self.assertEqual(activity[0]['payload']['latest_reply_head'], 'Sent the GeneCAD package to Manny.')
            self.assertEqual(activity[0]['evidence_ref'], '/s1.jsonl#byte=3')
            mail = next(item for item in items if item['source_id'] == 'work-gmail')
            self.assertEqual(mail['refs'], ['gmail:work-gmail', 'gmail:message:m1'])
            done = list_loops(runtime.connection, 'work', 'done')
            self.assertEqual([row['title'] for row in done], ['Send GeneCAD package'])
            self.assertEqual(list_loops(runtime.connection, 'work', 'open'), [])
            scheduler.close(); runtime.close()


if __name__ == '__main__':
    unittest.main()
