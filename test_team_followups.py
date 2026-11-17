import json
from pathlib import Path
import tempfile
import unittest

from team_runtime import TeamRuntime, SourceEvent
from team_runtime.models import RoleResult
from team_runtime.followups import evidence_units


def delta(unit, **changes):
    return {'key': 'packet-review', 'origin_ref': unit['origin_ref'], 'title': 'Review received packet',
        'owner': None, 'owner_confidence': 'unknown', 'status': 'unknown', 'next_check': 'Review supplied evidence',
        'evidence_refs': [unit['ref']], 'state_ref': unit['ref'], 'closure_evidence': [], 'supersedes': None, 'reopen': False, **changes}


class FollowupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.runtime = TeamRuntime(Path(self.temp.name)/'test.sqlite'); self.addCleanup(self.runtime.close)
        self.runtime.ensure_responsibility('aware', 'work', 'awareness', 0, 0)

    def ingest(self, identifier, units):
        self.runtime.accept_batch('work', identifier, None, '1', [SourceEvent(identifier, identifier, 1,
            {'followup_evidence': units}, 'original:'+identifier)])

    def scheduled(self, now):
        task = self.runtime.schedule_due(now)[0]
        return task, self.runtime.role_context(task['task_id'])

    def finish(self, task, result):
        return self.runtime.commit_role_result(task['task_id'], task['owner_id'], task['owner_generation'], result, consume_events=True)

    def test_admitted_email_fingerprint_matches_persisted_review(self):
        payload = {'threads': [{'id': 'thread', 'messages': [{'id': 'reply',
            'headers': {'from': 'Patrick', 'date': 'Tue, 17 Nov 2026 09:47:05 -0500',
                        'subject': 'Training', 'to': 'Logan'}, 'text': 'Tomorrow at 10 or 12?'}]}]}
        self.runtime.accept_batch('work', 'mail', None, '1', [SourceEvent('mail', 'mail', 1, payload, 'original:mail')])
        task, context = self.scheduled(1)
        self.assertEqual(self.runtime.context('work')['followup_registry']['coverage']['tracked_unit_versions_pending'], 1)
        self.finish(task, RoleResult('reviewed', followup_reviewed_refs=[unit['ref'] for unit in context.followup_evidence]))
        self.assertEqual(self.runtime.context('work')['followup_registry']['coverage']['tracked_unit_versions_pending'], 0)

    def test_index_repair_preserves_real_backlog_and_review_acknowledgments(self):
        from team_runtime.followups import repair_unit_index
        self.ingest('reviewed', [{'ref': 'one', 'origin_ref': 'thread:one', 'source_at': 10, 'text': 'First'}])
        task, context = self.scheduled(1)
        self.finish(task, RoleResult('reviewed', followup_reviewed_refs=['one']))
        self.ingest('pending', [{'ref': 'two', 'origin_ref': 'thread:two', 'source_at': 20, 'text': 'Second'}])
        db = self.runtime.connection
        reviews = db.execute('SELECT * FROM followup_unit_reviews').fetchall()
        db.execute("UPDATE followup_event_units SET fingerprint='wrong-order' WHERE ref='one'")
        self.assertEqual(self.runtime.context('work')['followup_registry']['coverage']['tracked_unit_versions_pending'], 2)
        result = repair_unit_index(db, 'work')
        self.assertEqual(result['indexed_events_repaired'], 1)
        self.assertEqual(self.runtime.context('work')['followup_registry']['coverage']['tracked_unit_versions_pending'], 1)
        self.assertEqual(db.execute('SELECT * FROM followup_unit_reviews').fetchall(), reviews)
        self.assertEqual(repair_unit_index(db, 'work')['indexed_events_repaired'], 0)
        self.assertEqual([event['event_id'] for event in self.runtime.pending_events('work')], ['pending'])

    def test_same_evidence_can_attach_only_strictly_older_supersession(self):
        from team_runtime.followups import apply
        old = {'ref': 'old', 'origin_ref': 'thread', 'source_at': 10, 'text': 'Monday?', 'source_record_ref': 'source_events:1', 'date_basis': 'original_message_time'}
        newer = dict(old, ref='new', source_at=20, text='Wednesday instead?')
        db = self.runtime.connection
        apply(db, 'work', 'old', [delta(old, key='proposal')], [old], 1)
        current = delta(newer, key='current', owner='Logan', owner_confidence='explicit', status='open')
        apply(db, 'work', 'new', [current], [newer], 2)
        before = dict(db.execute("SELECT * FROM followups WHERE source_key='thread#current'").fetchone())
        for change in [{'owner': 'Other'}, {'status': 'closed', 'closure_evidence': ['new']}, {'reopen': True}]:
            apply(db, 'work', 'conflict', [dict(current, supersedes='thread#proposal', **change)], [newer], 3)
            self.assertIsNone(db.execute("SELECT superseded_by FROM followups WHERE source_key='thread#proposal'").fetchone()[0])
        for bad in [dict(newer, source_at=9), dict(newer, ref='uncited')]:
            apply(db, 'work', 'bad', [delta(bad, key='current', owner='Logan', owner_confidence='explicit', status='open', supersedes='thread#proposal')], [bad], 3)
            self.assertIsNone(db.execute("SELECT superseded_by FROM followups WHERE source_key='thread#proposal'").fetchone()[0])
        for date, status in [(20, 'unknown'), (None, 'unknown'), (10, 'closed')]:
            db.execute("UPDATE followups SET source_at=?,status=? WHERE source_key='thread#proposal'", (date, status))
            apply(db, 'work', 'bad-predecessor', [dict(current, supersedes='thread#proposal')], [newer], 3)
            self.assertIsNone(db.execute("SELECT superseded_by FROM followups WHERE source_key='thread#proposal'").fetchone()[0])
        db.execute("UPDATE followups SET source_at=10,status='unknown' WHERE source_key='thread#proposal'")
        apply(db, 'work', 'attach', [dict(current, supersedes='thread#proposal', title='Do not overwrite description')], [newer], 4)
        after = dict(db.execute("SELECT * FROM followups WHERE source_key='thread#current'").fetchone())
        self.assertEqual(after['revision'], before['revision']+1)
        self.assertEqual({k:v for k,v in before.items() if k not in ('revision','updated_at')},
                         {k:v for k,v in after.items() if k not in ('revision','updated_at')})
        self.assertEqual(db.execute("SELECT superseded_by FROM followups WHERE source_key='thread#proposal'").fetchone()[0], 'thread#current')
        apply(db, 'work', 'repeat', [dict(current, supersedes='thread#proposal')], [newer], 5)
        self.assertEqual(db.execute("SELECT revision FROM followups WHERE source_key='thread#current'").fetchone()[0], after['revision'])

    def test_unrelated_chat_does_not_discard_external_reply_reconciliation(self):
        from team_runtime import UserPrincipal, Finding, DecisionProposal
        unit = {'ref': 'gmail:message:reply', 'origin_ref': 'gmail:thread:meeting', 'source_at': 20,
                'text': 'Can we meet Wednesday at 10?'}
        self.ingest('reply', [unit])
        task, context = self.scheduled(1)
        self.runtime.record_user_intent(UserPrincipal('logan', True, frozenset({'work'})), 'work',
            'Switch the UI to dark mode', 'native:unrelated')
        outcome = self.finish(task, RoleResult('old working brief', findings=[Finding('old narrative')],
            proposals=[DecisionProposal('plan', 'old plan', unit['ref'])],
            followups=[delta(context.followup_evidence[0], status='open')], followup_reviewed_refs=[unit['ref']]))
        self.assertEqual(outcome['status'], 'stale_mandate')
        self.assertTrue(outcome['source_evidence_reconciled'])
        self.assertEqual(outcome['consumed_events'], 1)
        self.assertEqual(self.runtime.connection.execute('SELECT status FROM followups').fetchone()[0], 'open')
        self.assertEqual(self.runtime.connection.execute('SELECT status FROM decision_proposals').fetchone()[0], 'stale')
        self.assertEqual(self.runtime.findings('work')[0]['work_status'], 'stale_mandate')
        self.assertEqual(len(self.runtime.findings('work', include_stale=True)), 1)
        from team_runtime.native_provider import CodexProvider
        memory = Path(self.temp.name)/'working-memory'
        memory.mkdir()
        (memory/'work-brief.json').write_text('existing current brief')
        CodexProvider(working_memory=memory).publish(task, RoleResult('stale', findings=[Finding('stale')]), outcome)
        self.assertEqual((memory/'work-brief.json').read_text(), 'existing current brief')

    def test_stale_source_reconciliation_cannot_override_newer_cancellation_or_owner(self):
        from team_runtime import UserPrincipal
        from team_runtime.followups import apply
        unit = {'ref': 'gmail:message:reply', 'origin_ref': 'gmail:thread:meeting', 'source_at': 20,
                'text': 'Can we meet Wednesday at 10?'}
        self.ingest('reply', [unit])
        task, context = self.scheduled(1)
        supplied = context.followup_evidence[0]
        correction = dict(supplied, ref='native-user:correction', source_at=30, text='Cancel this; Manny owns it now')
        self.runtime.record_user_intent(UserPrincipal('logan', True, frozenset({'work'})), 'work', correction['text'], correction['ref'])
        apply(self.runtime.connection, 'work', 'prior', [delta(supplied, status='open')], [supplied], 1)
        apply(self.runtime.connection, 'work', 'correction', [delta(correction, status='closed', owner='Manny',
            owner_confidence='explicit', closure_evidence=[correction['ref']])], [correction], 2)
        self.runtime.connection.commit()
        self.finish(task, RoleResult('old result', followups=[delta(supplied, status='open', owner='Logan')],
            followup_reviewed_refs=[unit['ref']]))
        row = self.runtime.connection.execute('SELECT status,owner,source_at FROM followups').fetchone()
        self.assertEqual(tuple(row), ('closed', 'Manny', 30))

    def test_stale_owner_cannot_acknowledge_or_change_external_evidence(self):
        unit = {'ref': 'gmail:message:reply', 'origin_ref': 'gmail:thread:meeting', 'source_at': 20, 'text': 'Wednesday?'}
        self.ingest('reply', [unit])
        task, context = self.scheduled(1)
        self.runtime.connection.execute('UPDATE tasks SET owner_generation=owner_generation+1 WHERE task_id=?', (task['task_id'],))
        self.runtime.connection.commit()
        outcome = self.finish(task, RoleResult('old owner', followups=[delta(context.followup_evidence[0])], followup_reviewed_refs=[unit['ref']]))
        self.assertEqual(outcome['status'], 'stale_owner')
        self.assertFalse(outcome['source_evidence_reconciled'])
        self.assertEqual(outcome['consumed_events'], 0)
        self.assertEqual(self.runtime.connection.execute('SELECT count(*) FROM followups').fetchone()[0], 0)
        self.assertEqual(self.runtime.connection.execute('SELECT count(*) FROM followup_unit_reviews').fetchone()[0], 0)

    def test_stale_mandate_holds_session_dependent_deltas_and_excerpt_reviews(self):
        from team_runtime import UserPrincipal
        units = [{'ref': 'gmail:message:reply', 'origin_ref': 'gmail:thread:meeting', 'source_at': 20, 'text': 'Wednesday?'},
                 {'ref': 'native-user:instruction', 'origin_ref': 'native-thread:root', 'source_at': 21, 'text': 'Book the meeting'}]
        self.ingest('mixed', units)
        task, context = self.scheduled(1)
        self.runtime.record_user_intent(UserPrincipal('logan', True, frozenset({'work'})), 'work', 'Wait', 'native:new')
        update = delta(context.followup_evidence[0], evidence_refs=[unit['ref'] for unit in units])
        outcome = self.finish(task, RoleResult('old', followups=[update], followup_reviewed_refs=[unit['ref'] for unit in units]))
        self.assertFalse(outcome['source_evidence_reconciled'])
        self.assertEqual(outcome['consumed_events'], 0)
        self.assertEqual(self.runtime.connection.execute('SELECT count(*) FROM followups').fetchone()[0], 0)
        self.assertEqual(self.runtime.connection.execute('SELECT count(*) FROM followup_unit_reviews').fetchone()[0], 0)

    def test_undated_condition_enrichment_cannot_promote_state_or_owner(self):
        from team_runtime.followups import apply
        old = {'ref': 'drive:file:notes', 'origin_ref': 'drive:file:notes', 'source_at': 10,
               'date_basis': 'document_modified_time_not_request_date', 'text': 'Confirm travel',
               'source_record_ref': 'source_events:1'}
        new = dict(old, ref='drive:file:transcript#chunk', origin_ref='drive:file:transcript',
                   source_at=20, text='Return Wednesday or Thursday depending on training days')
        initial = delta(old, owner='Logan', owner_confidence='explicit')
        db = self.runtime.connection
        apply(db, 'work', 'old', [initial], [old], 1)
        update = dict(initial, evidence_refs=[new['ref']], state_ref=new['ref'],
            next_check='Wait for training days before deciding Wednesday or Thursday return')
        for change in [{'status': 'open'}, {'owner': 'Manny'}, {'reopen': True},
                       {'status': 'closed', 'closure_evidence': [new['ref']]}]:
            apply(db, 'work', 'reject', [dict(update, **change)], [new], 2)
            self.assertEqual(db.execute('SELECT revision FROM followups').fetchone()[0], 1)
        apply(db, 'work', 'enrich', [update], [new], 3)
        row = dict(db.execute('SELECT * FROM followups').fetchone())
        self.assertEqual(row['status'], 'unknown')
        self.assertIsNone(row['source_at'])
        self.assertEqual(row['owner'], 'Logan')
        self.assertEqual(row['next_check'], update['next_check'])
        self.assertEqual(set(json.loads(row['evidence_refs'])), {old['ref'], new['ref']})
        apply(db, 'work', 'repeat', [update], [new], 4)
        self.assertEqual(db.execute('SELECT revision FROM followups').fetchone()[0], row['revision'])

    def test_original_reference_survives_thread_identity_enrichment_and_related_limit(self):
        from team_runtime.followups import apply, related
        original = {'ref': 'original:user', 'origin_ref': 'legacy:item', 'source_at': 10,
                    'date_basis': 'original_provider_time', 'source_record_ref': 'source_events:1', 'text': 'A request'}
        apply(self.runtime.connection, 'work', 'first', [delta(original)], [original], 1)
        for index in range(70):
            other = dict(original, ref='other:'+str(index), origin_ref='native-thread:home')
            apply(self.runtime.connection, 'work', str(index), [delta(other, key='other-'+str(index))], [other], 2+index)
        enriched = dict(original, origin_ref='native-thread:home', source_at=20)
        rows, window = related(self.runtime.connection, 'work', [enriched])
        self.assertEqual(rows[0]['source_key'], 'legacy:item#packet-review')
        self.assertEqual(len(rows), 64)
        self.assertGreater(window['omitted'], 0)

    def test_unit_budget_defers_event_consumption_and_duplicates_are_not_reanalysed(self):
        units = [{'ref': 'message:'+str(i), 'origin_ref': 'thread:'+str(i), 'source_at': 1700000000+i, 'text': 'Received evidence'} for i in range(30)]
        self.ingest('batch', units)
        task, context = self.scheduled(1)
        self.assertEqual(len(context.followup_evidence), 24)
        self.assertEqual(context.context_window['followup_evidence']['omitted'], 6)
        result = self.finish(task, RoleResult('reviewed first portion', followup_reviewed_refs=[u['ref'] for u in context.followup_evidence]))
        self.assertEqual(result['consumed_events'], 0)
        task, context = self.scheduled(2)
        self.assertEqual(len(context.followup_evidence), 6)
        result = self.finish(task, RoleResult('remaining', followup_reviewed_refs=[u['ref'] for u in context.followup_evidence]))
        self.assertEqual(result['consumed_events'], 1)
        self.ingest('duplicate-provider-snapshot', units)
        task, context = self.scheduled(3)
        self.assertEqual(context.followup_evidence, [])
        self.finish(task, RoleResult('already reviewed'))
        self.assertEqual(self.runtime.context('work')['followup_registry']['coverage']['reviewed_original_units'], 30)

    def test_round_robin_keeps_later_event_visible_and_skips_nonfitting_units(self):
        self.ingest('many', [{'ref': 'large:'+str(i), 'origin_ref': 'thread:large',
            'source_at': 1700000000, 'text': 'x'*12000} for i in range(6)] + [
            {'ref': 'trailing-small', 'origin_ref': 'thread:large', 'source_at': 1700000000, 'text': 'Fits remaining budget'}])
        self.ingest('small', [{'ref': 'small', 'origin_ref': 'thread:small',
            'source_at': 1700000000, 'text': 'Relevant later evidence'}])
        task, context = self.scheduled(1)
        self.assertIn('small', [u['ref'] for u in context.followup_evidence[:2]])
        self.assertIn('trailing-small', [u['ref'] for u in context.followup_evidence])
        self.assertLess(len(json.dumps(context.followup_evidence).encode()), 48*1024)
        self.assertGreater(context.context_window['followup_evidence']['omitted'], 0)

    def test_reviewed_long_version_does_not_mask_short_unreviewed_version(self):
        original = {'ref': 'same', 'origin_ref': 'thread:same', 'source_at': 1700000000,
                    'text': 'Long original evidence'}
        self.ingest('long', [original])
        task, context = self.scheduled(1)
        self.finish(task, RoleResult('reviewed', followup_reviewed_refs=['same']))
        self.ingest('duplicate-long', [original])
        self.ingest('short', [dict(original, text='Short version')])
        task, context = self.scheduled(2)
        self.assertEqual([u['text'] for u in context.followup_evidence], ['Short version'])
        self.finish(task, RoleResult('reviewed second version', followup_reviewed_refs=['same']))
        self.assertEqual(self.runtime.pending_events('work'), [])

    def test_acknowledgment_required_and_unrelated_updates_preserve_candidate(self):
        unit = {'ref': 'mail:packet', 'origin_ref': 'thread:packet', 'source_at': 1700000000, 'text': 'Review packet'}
        self.ingest('packet', [unit])
        task, context = self.scheduled(1)
        result = self.finish(task, RoleResult('retained', followups=[delta(unit)]))
        self.assertEqual(result['consumed_events'], 0)
        task, context = self.scheduled(2)
        self.assertEqual(context.followups[0]['key'], 'packet-review')
        self.finish(task, RoleResult('fully considered', followup_reviewed_refs=[unit['ref']]))
        self.ingest('unrelated', [{'ref': 'mail:other', 'origin_ref': 'thread:other', 'source_at': 1700000010, 'text': 'Unrelated news'}])
        task, context = self.scheduled(3)
        self.finish(task, RoleResult('new brief without old packet', followup_reviewed_refs=['mail:other']))
        self.assertEqual(self.runtime.memory_page('work', 'followups')['records'][0]['title'], 'Review received packet')
        self.assertEqual(self.runtime.commitments('work'), [])

    def test_equal_state_context_enrichment_preserves_state_and_original_dates(self):
        from team_runtime.followups import apply
        units = evidence_units([{'record_id': 1, 'payload': {'followup_evidence': [
            {'ref': 'request', 'origin_ref': 'thread', 'source_at': 200, 'text': 'What is CSU?'},
            {'ref': 'announcement', 'origin_ref': 'thread', 'source_at': 100, 'text': 'CSU funding program'},
            {'ref': 'later-context', 'origin_ref': 'thread', 'source_at': 300, 'text': 'Additional context'},
            {'ref': 'equal-context', 'origin_ref': 'thread', 'source_at': 200, 'text': 'Same-time context'}]}}])
        base = delta(units[0], status='closed', owner='Manny', owner_confidence='explicit',
                     closure_evidence=['request'])
        apply(self.runtime.connection, 'work', 'first', [base], units, 1)
        units[1]['source_record_ref'] = 'source_events:2'
        enriched = dict(base, title='Clarify CSU funding program', next_check='Retain funding reference',
                        evidence_refs=['request', 'announcement', 'later-context', 'equal-context'])
        apply(self.runtime.connection, 'work', 'second', [enriched], units, 2)
        row = dict(self.runtime.connection.execute('SELECT * FROM followups').fetchone())
        self.assertEqual(row['title'], enriched['title'])
        self.assertEqual(row['source_at'], 200)
        self.assertEqual(row['first_source_at'], 200)
        self.assertEqual(set(json.loads(row['source_record_refs'])), {'source_events:1', 'source_events:2'})
        self.assertEqual(row['status'], 'closed')
        self.assertEqual(row['owner'], 'Manny')
        self.assertEqual(json.loads(row['closure_evidence']), ['request'])
        self.assertEqual(set(json.loads(row['evidence_refs'])), set(enriched['evidence_refs']))

    def test_equal_state_conflicting_enrichment_attaches_evidence_without_reassigning(self):
        from team_runtime.followups import apply
        units = evidence_units([{'record_id': 1, 'payload': {'followup_evidence': [
            {'ref': 'done', 'origin_ref': 'thread', 'source_at': 200, 'text': 'Completed'},
            {'ref': 'context', 'origin_ref': 'thread', 'source_at': 100, 'text': 'Older request'}]}}])
        base = delta(units[0], status='closed', owner='Manny', owner_confidence='explicit', closure_evidence=['done'])
        apply(self.runtime.connection, 'work', 'first', [base], units, 1)
        conflict = dict(base, status='open', owner='Logan', title='Misleading reassignment',
                        next_check='Do again', evidence_refs=['done', 'context'])
        apply(self.runtime.connection, 'work', 'second', [conflict], units, 2)
        row = dict(self.runtime.connection.execute('SELECT * FROM followups').fetchone())
        for field in ('status', 'owner', 'owner_confidence', 'title', 'next_check'):
            self.assertEqual(row[field], base[field])
        self.assertEqual(set(json.loads(row['evidence_refs'])), {'done', 'context'})
        self.assertEqual(self.runtime.context('work')['followup_registry']['coverage']['date_conflicts_pending'], 1)
        self.runtime.connection.execute("UPDATE followups SET superseded_by='other'")
        apply(self.runtime.connection, 'work', 'third', [dict(base, title='Must stay unchanged',
              evidence_refs=['done', 'context'])], units, 3)
        row = dict(self.runtime.connection.execute('SELECT * FROM followups').fetchone())
        self.assertEqual(row['title'], base['title'])
        self.assertEqual(row['revision'], 2)

    def test_native_gmail_slack_document_shapes_preserve_dates_labels_and_omissions(self):
        events = [{'record_id': 5, 'payload': {'messages': [{'id': 'm', 'thread_id': 't', 'email_ts': '2026-11-12T15:40:50-05:00', 'labels': ['DRAFT']}],
            'threads': [{'id': 't', 'messages': [{'id': 'm', 'headers': {'subject': 'Quote'}, 'text': 'Attached quotation', 'truncated': True}]}]}}]
        mail = evidence_units(events)[0]
        self.assertIn('DRAFT', mail['text']); self.assertTrue(mail['content_omitted'])
        self.assertEqual(mail['source_record_ref'], 'source_events:5')
        self.assertEqual(mail['source_at'], 1794516050)
        slack = evidence_units([{'record_id': 6, 'payload': {'threads': [{'channel_id': 'D123', 'thread_ts': '1700000000.000001',
            'text': 'Channel: DM (ID: D123)\nMessage_ts: 1700000010.000001\nReply received', 'truncated': True}]}}])[0]
        self.assertEqual(slack['origin_ref'], 'slack:D123:1700000000.000001')
        self.assertTrue(slack['content_omitted'])
        replay = evidence_units([{'record_id': 99, 'payload': {'followup_evidence': [mail]}}])[0]
        self.assertEqual(replay['source_record_ref'], 'source_events:5')
        doc = evidence_units([{'evidence_ref': 'file:context', 'payload': {'kind': 'document_content', 'path': '/fixture/context.md', 'text': 'Historic request', 'truncated': True}}])[0]
        self.assertIsNone(doc['source_at']); self.assertTrue(doc['content_omitted'])

    def test_interval_progress_is_separate_from_analyst_review(self):
        self.runtime.accept_batch('work', 'backfill', None, '1', [SourceEvent('progress', 'progress', 1,
            {'kind': 'reconciliation_progress', 'reconciliation_progress': {'job_id': 'two-weeks', 'start': '2026-10-30', 'end': '2026-11-13', 'total_staged': 12, 'consumed_through': 2, 'remaining_staged': 10, 'content_gap_count': 1}}, 'backfill:progress')])
        coverage = self.runtime.context('work')['followup_registry']['coverage']
        self.assertEqual(coverage['windows'][0]['remaining_staged'], 10)
        self.assertEqual(coverage['windows'][0]['start'], '2026-10-30')
        self.assertEqual(coverage['reviewed_original_units'], 0)
        self.assertEqual(self.runtime.memory_page('work', 'followup_coverage')['total_matching'], 1)

    def test_provider_coverage_and_ingestion_progress_remain_distinct(self):
        events = []
        for name, complete in [('mail', True), ('dms', False)]:
            events.append(SourceEvent(name, name, 1, {
                'historical_reconciliation': {'job_id': 'job', 'source_id': name},
                'backfill_coverage': {'source_id': name, 'start': 1, 'end': 2, 'listing_complete': complete}}, name))
        events.append(SourceEvent('progress', 'progress', 1, {'reconciliation_progress': {
            'job_id': 'job', 'listing_tasks_complete': 1, 'listing_tasks_total': 2, 'remaining_staged': 3}}, 'progress'))
        self.runtime.accept_batch('work', 'history', None, '1', events)
        rows = self.runtime.memory_page('work', 'followup_coverage')['records']
        self.assertEqual({r['source_id'] for r in rows}, {'mail', 'dms', 'history:progress'})
        progress = next(r for r in rows if r['source_id'] == 'history:progress')['payload']
        self.assertEqual(progress['listing_tasks_total'], 2)
        self.assertEqual(progress['remaining_staged'], 3)

    def test_assistant_claim_cannot_supply_closure_proof(self):
        self.runtime.accept_batch('work', 'assistant', None, '1', [SourceEvent('claim','claim',1,
            {'text': 'I completed the work', 'role': 'assistant', 'timestamp': '2026-11-12T12:00:00Z'}, 'session:claim')])
        task, context = self.scheduled(1)
        unit = context.followup_evidence[0]
        with self.assertRaisesRegex(ValueError, 'not closure proof'):
            self.finish(task, RoleResult('closure', followups=[delta(unit, status='closed', closure_evidence=[unit['ref']])]))
        self.assertEqual(self.runtime.context('work')['followup_registry']['total'], 0)
