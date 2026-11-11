"""Assistant conversation core tests.

The reasoning provider and worker gateway here are synthetic: they return
scripted text so the tests can check what the service supplied, stored,
applied and refused. Nothing here demonstrates real model judgment.
"""
import json
from pathlib import Path
import tempfile
import unittest

from team_runtime import SourceEvent, TeamRuntime, UserPrincipal
from team_runtime.assistant import HOME, AssistantService, RequestConflict, decode_reply
from team_runtime.models import AuthenticationRequired, ScopeDenied


SCOPE = 'afternoon'
USER = UserPrincipal('logan', True, frozenset({SCOPE}))


class Crash(BaseException):
    """Simulates the process dying mid-inference (not caught as a provider failure)."""


class ScriptedProvider:
    """Synthetic reasoner: each call pops the next script function, which sees the real turn."""

    def __init__(self):
        self.script = []
        self.turns = []

    def respond(self, turn):
        self.turns.append(turn)
        return self.script.pop(0)(turn)


def reply(text, changes=(), refs=()):
    return {'reply': text, 'changes': list(changes), 'evidence_refs': list(refs)}


class FakeWorker:
    """Synthetic worker gateway. Only this object knows the worker's private facts."""

    def __init__(self, binding):
        self.binding = dict(binding)
        self.live = True
        self.submissions = []
        self.outbox = []
        self.fail_submit = False

    def inspect(self, binding):
        if not self.live:
            return {'status': 'gone', 'binding': None, 'detail': 'process exited'}
        return {'status': 'live', 'binding': dict(self.binding), 'detail': 'loaded'}

    def submit(self, binding, text, operation_id):
        self.submissions.append((dict(binding), text, operation_id))
        if self.fail_submit:
            raise TimeoutError('no acknowledgement from worker host')
        return {'status': 'submitted', 'detail': 'queued in worker input', 'evidence_ref': f'worker-input:{operation_id}'}

    def emit(self, kind, text, in_reply_to=None):
        self.outbox.append({'id': f'w{len(self.outbox) + 1}', 'kind': kind, 'text': text,
                            'evidence_ref': f'worker-transcript:{len(self.outbox) + 1}', 'in_reply_to': in_reply_to})

    def poll(self, binding, cursor):
        start = int(cursor or 0)
        return {'status': 'ok', 'cursor': str(len(self.outbox)), 'events': self.outbox[start:]}


ML_BINDING = {'target_id': 'ml-worker', 'kind': 'codex_thread', 'thread_id': 'thr-ml-1', 'process': 'pid-4100@ticks-77'}


class AssistantTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / 'team.db'
        self.provider = ScriptedProvider()
        self.worker = FakeWorker(ML_BINDING)
        self.now = [1000.0]
        self.open()

    def tearDown(self):
        self.runtime.close()
        self.directory.cleanup()

    def open(self):
        self.runtime = TeamRuntime(self.path)
        self.service = AssistantService(self.runtime, self.provider, self.worker, clock=lambda: self.now[0])

    def restart(self):
        self.runtime.close()
        self.open()

    def tick(self, seconds=1.0):
        self.now[0] += seconds

    def kinds(self, conversation_id):
        return [(event['kind'], event['status']) for event in self.service.events(conversation_id, limit=200)]

    def test_ordinary_afternoon_dialogue(self):
        conversation = self.service.open_conversation(USER, SCOPE, 'afternoon-1')
        cid = conversation['conversation_id']
        self.assertEqual(conversation['recipient'], HOME)

        # 1. Priorities; the synthetic reasoner interprets the user's words into a decision and a commitment.
        self.provider.script.append(lambda turn: reply(
            'Validation is first for the morning review; cost study deferred. I am tracking the chart review.',
            [{'kind': 'correction', 'key': 'internal_review_time', 'value': 'tomorrow morning', 'expected_revision': 0},
             {'kind': 'commitment', 'text': 'Remind Logan to review the validation chart'}]))
        first = self.service.user_text(USER, cid, "Get the ML validation ready for tomorrow morning's internal review; "
                                       'the cost study can wait. Remind me to review the chart.', 'req-1')
        self.assertEqual(first['status'], 'answered')
        self.assertTrue(first['deliverable'])
        turn = self.provider.turns[0]
        self.assertTrue(turn.user_authority)
        self.assertIn('Remind me to review the chart', turn.trigger['text'])
        self.assertEqual(turn.context['conversation']['recipient'], HOME)
        intents = self.runtime.user_intents(SCOPE)
        self.assertEqual(intents[0]['source_ref'], f"assistant:{cid}:{first['event_id']}")
        decision = self.runtime.decisions(SCOPE, 'internal_review_time')[0]
        self.assertEqual((decision['value'], decision['revision']), ('tomorrow morning', 1))
        self.assertTrue(decision['evidence_ref'].startswith(f"assistant:{cid}:{first['reply_event_id']}:"))
        commitment = self.runtime.commitments(SCOPE)[0]
        self.assertEqual(commitment['principal_id'], 'logan')
        self.assertEqual(first['applied'][1]['user_event_id'], first['event_id'])

        # Spoken rendition is distinct from the backing reply and from hearing/acknowledgement.
        rendition = self.service.record_rendition(cid, first['reply_event_id'], 'Validation first; I will remind you about the chart.', 'say-1')
        self.service.record_playback(cid, rendition['event_id'], 'started', 'play-1a')
        self.service.record_playback(cid, rendition['event_id'], 'completed', 'play-1b')
        with self.assertRaises(ValueError):
            self.service.record_playback(cid, rendition['event_id'], 'started', 'play-1c')

        # 2. Source update arrives; an evidence-triggered turn cannot change authority.
        self.runtime.accept_batch(SCOPE, 'review-calendar', None, 'c1', [SourceEvent(
            'src-delay', 'validation-data', 1, {'text': 'Validation data delayed until tomorrow afternoon'}, 'calendar:evt-9')])
        self.runtime.record_source_poll(SCOPE, 'review-calendar', accepted_events=1, observed_at=self.now[0])
        self.tick()

        # 3. While that evidence turn is in flight the user answers; the late evidence reply goes stale.
        def evidence_turn(turn):
            self.assertFalse(turn.user_authority)
            pending = turn.context['team_context']['pending_events']
            self.assertIn('delayed until tomorrow afternoon', json.dumps(pending))
            self.provider.script.append(lambda inner: reply(
                'Moved the internal review intent to after three tomorrow; booking is not confirmed.',
                [{'kind': 'correction', 'key': 'internal_review_time', 'value': 'tomorrow after 15:00', 'expected_revision': 1}]))
            nested = self.service.user_text(USER, cid, 'Yes, after three.', 'req-2')
            self.assertEqual(nested['status'], 'answered')
            return reply('Keep the morning review as planned.',
                         [{'kind': 'correction', 'key': 'internal_review_time', 'value': 'tomorrow morning', 'expected_revision': 2},
                          {'kind': 'commitment', 'text': 'Book a morning room'}], ['calendar:evt-9'])

        self.provider.script.append(evidence_turn)
        late = self.service.consider(USER, cid, 'source event src-delay affects the morning review', 'consider-1')
        self.assertEqual(late['status'], 'stale')
        self.assertFalse(late['deliverable'])
        self.assertIn('conversation advanced during inference (new user turn, correction or recipient change)', late['stale_reasons'])
        current = self.runtime.decisions(SCOPE, 'internal_review_time')[0]
        self.assertEqual((current['value'], current['revision']), ('tomorrow after 15:00', 2))
        self.assertEqual(current['supersedes'], decision['decision_id'])
        self.assertEqual(len(self.runtime.commitments(SCOPE)), 1)
        stale_proposals = [p for p in self.runtime.proposals(SCOPE) if p['status'] == 'stale']
        self.assertEqual(stale_proposals[0]['value'], 'tomorrow morning')
        with self.assertRaises(ValueError):
            self.service.record_rendition(cid, late['reply_event_id'], 'Keep the morning review.', 'say-stale')
        self.assertEqual(self.service._event(cid, late['reply_event_id'])['status'], 'stale')

        # 4. Talk to the exact ML worker; the home reasoner is not consulted.
        calls_before = len(self.provider.turns)
        selected = self.service.select_worker(USER, cid, ML_BINDING, 'sel-1')
        self.assertEqual((selected['status'], selected['generation']), ('selected', 1))
        ask = self.service.user_text(USER, cid, 'Why does that chart look odd?', 'req-3', modality='voice_transcript')
        self.assertEqual(ask['status'], 'submitted')
        self.assertEqual(self.worker.submissions[-1][1:], ('Why does that chart look odd?', ask['operation_id']))
        self.assertEqual(self.worker.submissions[-1][0], ML_BINDING)
        self.worker.emit('reply', 'Samples 17-24 were held out after a calibration anomaly.', ask['operation_id'])
        polled = self.service.poll_workers(cid)
        self.assertEqual(polled[0]['status'], 'ok')
        worker_reply = self.service._event(cid, polled[0]['stored_event_ids'][0])
        self.assertEqual((worker_reply['kind'], worker_reply['reply_to']), ('worker_reply', ask['event_id']))
        self.assertIn('worker_reply', json.dumps(self.runtime.pending_events(SCOPE)))
        instruct = self.service.user_text(USER, cid, 'Keep those samples out and rerun; flag if the score drops more than two points.', 'req-4')
        self.assertEqual(instruct['status'], 'submitted')
        self.assertEqual(len(self.provider.turns), calls_before)

        # 5. Return home; work continues and the actual exchange reaches the home reasoner.
        self.service.return_home(USER, cid, 'home-1')
        self.tick()
        seen = {}

        def informed_return(turn):
            seen['context'] = turn.context
            return reply('The rerun is continuing; review intent is after three; chart review still owed.')

        self.provider.script.append(informed_return)
        back = self.service.user_text(USER, cid, 'Leave that running; back to priorities.', 'req-5')
        self.assertEqual(back['status'], 'answered')
        worker = seen['context']['workers'][0]
        self.assertEqual((worker['target_id'], worker['status']), ('ml-worker', 'active'))
        exchange = json.dumps(worker['recent_exchange'])
        self.assertIn('Samples 17-24 were held out', exchange)
        self.assertIn('flag if the score drops more than two points', exchange)
        self.assertEqual([item['operation_id'] for item in worker['awaiting_reply']], [instruct['operation_id']])
        self.assertTrue(worker['updates_possibly_unretrieved'])
        team = seen['context']['team_context']
        self.assertEqual([d['value'] for d in team['decisions']], ['tomorrow after 15:00'])
        self.assertEqual(len(team['commitments']), 1)
        health = {row['source_id']: row['fresh'] for row in seen['context']['source_health']}
        self.assertEqual(health, {'review-calendar': True, f'assistant-worker:{cid}:ml-worker:1': True})
        recent = json.dumps(seen['context']['recent_events'])
        self.assertIn('"status":"stale"', recent.replace(' ', ''))
        self.assertIn('"kind":"rendition","actor":"voice","status":"completed"', recent.replace(' ', ''))

        # 6. Crash during the next home inference, then restart.
        def crash(turn):
            raise Crash()

        self.provider.script.append(crash)
        with self.assertRaises(Crash):
            self.service.user_text(USER, cid, 'What should I do next?', 'req-6')
        self.restart()
        self.assertEqual(len(self.service.recovered), 1)
        replay = self.service.user_text(USER, cid, 'What should I do next?', 'req-6')
        self.assertEqual((replay['status'], replay['replayed']), ('uncertain', True))
        self.assertEqual(self.provider.script, [])
        self.assertIn(('attempt_uncertain', 'uncertain'), self.kinds(cid))
        self.assertEqual(self.runtime.decisions(SCOPE, 'internal_review_time')[0]['value'], 'tomorrow after 15:00')
        self.assertEqual(len(self.runtime.commitments(SCOPE)), 1)
        self.assertEqual(self.service.conversation(cid)['recipient'], HOME)

        # Explicit retry of the still-current turn; the uncertain attempt is visible to the reasoner.
        self.provider.script.append(lambda turn: (
            self.assertEqual(turn.context['uncertain_attempts'][0]['kind'], 'backing'),
            reply('Next: the chart review, after the rerun result lands.'))[1])
        retried = self.service.retry_backing(USER, cid, replay['event_id'], 'retry-6')
        self.assertEqual(retried['status'], 'answered')
        again = self.service.retry_backing(USER, cid, replay['event_id'], 'retry-6b')
        self.assertEqual(again['status'], 'refused')

        # 7. Worker result after restart: binding and cursor survive; playback never acknowledges.
        self.worker.emit('result', 'Rerun finished: score dropped 3 points.', instruct['operation_id'])
        polled = self.service.poll_workers(cid)
        result_event = self.service._event(cid, polled[0]['stored_event_ids'][0])
        self.assertEqual((result_event['kind'], result_event['status'], result_event['reply_to']),
                         ('worker_result', 'unacknowledged', instruct['event_id']))
        self.assertEqual(self.service.poll_workers(cid)[0]['stored_event_ids'], [])
        notice = self.service.record_rendition(cid, result_event['event_id'], 'The rerun dropped three points, past your threshold.', 'say-7')
        self.service.record_playback(cid, notice['event_id'], 'interrupted', 'play-7')
        self.assertEqual(self.service._event(cid, result_event['event_id'])['status'], 'unacknowledged')
        self.service.acknowledge(USER, cid, result_event['event_id'], 'ack-7')
        self.assertEqual(self.service._event(cid, result_event['event_id'])['status'], 'acknowledged')

        ordered = [event['seq'] for event in self.service.events(cid, limit=200)]
        self.assertEqual(ordered, sorted(ordered))

    def test_changed_or_gone_worker_blocks_delivery(self):
        cid = self.service.open_conversation(USER, SCOPE, 'c2')['conversation_id']
        self.service.select_worker(USER, cid, ML_BINDING, 'sel')
        self.worker.binding['process'] = 'pid-9999@ticks-1'  # same thread resumed in a new process
        blocked = self.service.user_text(USER, cid, 'Cancel the rerun.', 'req')
        self.assertEqual(blocked['status'], 'blocked')
        self.assertEqual(self.worker.submissions, [])
        self.assertEqual(self.service.conversation(cid)['recipient']['binding_status'], 'fenced')
        self.worker.live = False
        unavailable = self.service.select_worker(USER, cid, self.worker.binding, 'sel-2')
        self.assertEqual(unavailable['status'], 'unavailable')
        self.assertIn(('recipient_unavailable', 'refused'), self.kinds(cid))

    def test_new_identity_registers_new_generation_and_fences_old(self):
        cid = self.service.open_conversation(USER, SCOPE, 'c-gen')['conversation_id']
        self.assertEqual(self.service.select_worker(USER, cid, ML_BINDING, 's1')['generation'], 1)
        self.worker.binding = dict(ML_BINDING, process='pid-5000@ticks-90')
        second = self.service.select_worker(USER, cid, self.worker.binding, 's2')
        self.assertEqual(second['generation'], 2)
        statuses = {row['generation']: row['status'] for row in self.service._rows(
            'SELECT generation,status FROM assistant_bindings WHERE conversation_id=?', (cid,))}
        self.assertEqual(statuses, {1: 'fenced', 2: 'active'})
        polls = self.service.poll_workers(cid)
        self.assertEqual([row['generation'] for row in polls], [2])
        source = f'assistant-worker:{cid}:{ML_BINDING["target_id"]}:1'
        self.runtime.record_source_poll(SCOPE, source, error='old failure')
        self.assertEqual(self.runtime.source_polling_state(SCOPE, source), 'retired')
        self.assertEqual(next(row for row in self.runtime.status(SCOPE)['sources'] if row['source_id'] == source)['last_error'], 'old failure')

    def test_uncertain_submission_is_not_retried(self):
        cid = self.service.open_conversation(USER, SCOPE, 'c3')['conversation_id']
        self.service.select_worker(USER, cid, ML_BINDING, 'sel')
        self.worker.fail_submit = True
        first = self.service.user_text(USER, cid, 'Rerun it.', 'req')
        self.assertEqual(first['status'], 'uncertain')
        again = self.service.user_text(USER, cid, 'Rerun it.', 'req')
        self.assertEqual((again['status'], again['replayed']), ('uncertain', True))
        self.assertEqual(len(self.worker.submissions), 1)
        self.assertEqual(len(self.runtime.user_intents(SCOPE)), 1)
        self.assertIn(('user_text', 'delivery_uncertain'), self.kinds(cid))

    def test_request_idempotency_and_conflict(self):
        cid = self.service.open_conversation(USER, SCOPE, 'c4')['conversation_id']
        self.provider.script.append(lambda turn: reply('Noted.'))
        first = self.service.user_text(USER, cid, 'Hello', 'req')
        replayed = self.service.user_text(USER, cid, 'Hello', 'req')
        self.assertEqual((replayed['reply_event_id'], replayed['replayed']), (first['reply_event_id'], True))
        with self.assertRaises(RequestConflict):
            self.service.user_text(USER, cid, 'Different words', 'req')
        self.assertEqual(len(self.provider.turns), 1)

    def test_authority_boundaries(self):
        cid = self.service.open_conversation(USER, SCOPE, 'c5')['conversation_id']
        with self.assertRaises(AuthenticationRequired):
            self.service.user_text(UserPrincipal('logan', False, frozenset({SCOPE})), cid, 'hi', 'r1')
        with self.assertRaises(ScopeDenied):
            self.service.user_text(UserPrincipal('mallory', True, frozenset({SCOPE})), cid, 'hi', 'r2')
        self.provider.script.append(lambda turn: reply('Logged.', [{'kind': 'commitment', 'text': 'Invented promise'}]))
        evidence = self.service.consider(USER, cid, 'worker reported progress', 'r3')
        self.assertEqual(evidence['rejected'][0]['error'], 'NotAuthorized')
        self.assertEqual(self.runtime.commitments(SCOPE), [])
        # A stale expected revision is rejected and the reply is not deliverable.
        self.provider.script.append(lambda turn: reply('Set to Friday.', [
            {'kind': 'correction', 'key': 'deadline', 'value': 'Friday', 'expected_revision': 4}]))
        unconfirmed = self.service.user_text(USER, cid, 'Make the deadline Friday.', 'r4')
        self.assertEqual((unconfirmed['status'], unconfirmed['deliverable']), ('unconfirmed', False))
        self.assertEqual(self.runtime.decisions(SCOPE, 'deadline'), [])

    def test_commitment_flag_keeps_commitment_open(self):
        cid = self.service.open_conversation(USER, SCOPE, 'c6')['conversation_id']
        commitment = self.runtime.add_commitment(USER, SCOPE, 'Review chart', 'test')
        flagged = self.service.flag_commitment(cid, commitment['commitment_id'], 'blocked', 'data delayed', 'calendar:evt-9', 'f1')
        self.assertEqual(flagged['commitment_status'], 'open')
        self.provider.script.append(lambda turn: reply('Blocked: data delayed.'))
        self.service.user_text(USER, cid, 'Status?', 'r1')
        self.assertEqual(self.provider.turns[0].context['commitment_flags'][0]['state'], 'blocked')
        with self.assertRaises(KeyError):
            self.service.flag_commitment(cid, 'commitment_missing', 'blocked', 'x', 'y', 'f2')
        self.assertEqual(self.service.flag_commitment(cid, 'commitment_missing', 'blocked', 'x', 'y', 'f2')['status'], 'refused')

    def test_provider_failure_and_invalid_reply(self):
        cid = self.service.open_conversation(USER, SCOPE, 'c7')['conversation_id']
        self.provider.script.append(lambda turn: {'reply': 'missing fields'})
        failed = self.service.user_text(USER, cid, 'Hi', 'r1')
        self.assertEqual((failed['status'], failed['deliverable']), ('failed', False))
        self.assertIn(('backing_failed', 'failed'), self.kinds(cid))
        with self.assertRaises(ValueError):
            decode_reply({'reply': 'x', 'changes': [{'kind': 'correction', 'key': 'k', 'value': 1}], 'evidence_refs': []})

    def test_recovers_user_intent_recorded_before_event(self):
        cid = self.service.open_conversation(USER, SCOPE, 'c8')['conversation_id']
        self.runtime.record_user_intent(USER, SCOPE, 'Stop the cost study', f'assistant:{cid}:ae_lost')
        self.restart()
        event = self.service._event(cid, 'ae_lost')
        self.assertEqual((event['kind'], event['status'], event['text']), ('user_text', 'uncertain', 'Stop the cost study'))

    def test_context_is_bounded_and_reports_source_health(self):
        cid = self.service.open_conversation(USER, SCOPE, 'c9')['conversation_id']
        self.runtime.record_source_poll(SCOPE, 'mail', error='auth expired', observed_at=self.now[0])
        self.runtime.record_source_poll(SCOPE, 'calendar', observed_at=self.now[0] - 5000)
        for index in range(40):
            self.service.record_voice_utterance(cid, 'x' * 3000, f'v{index}', playback='completed')
        context = self.service.context_for(cid, USER)
        self.assertLessEqual(len(json.dumps(context, separators=(',', ':')).encode()), self.service.context_bytes + 2048)
        self.assertLess(context['context_window']['recent_events']['included'], 40)
        self.assertTrue(all(event['text_truncated'] for event in context['recent_events']))
        health = {row['source_id']: row['fresh'] for row in context['source_health']}
        self.assertEqual(health, {'calendar': False, 'mail': False})


if __name__ == '__main__':
    unittest.main()
