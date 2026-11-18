import json
import unittest

from team_runtime.connected_sources import ConnectedSource
from team_runtime.connected_content import body_text, redact, TextBudget, next_slack


class Client:
    def __init__(self, handler): self.handler = handler; self.calls = []
    def read(self, tool, args, **identity):
        self.calls.append((tool, args, identity))
        return self.handler(tool, args)


def source(kind, client, **extra):
    return ConnectedSource('source', 'work', {'kind': kind, 'include_content': True,
        'link_id': 'account', 'account_email': 'user@example.test', **extra}, client)


class ContentTests(unittest.TestCase):
    def test_drive_queues_fresh_document_while_old_continuation_uses_fetch_limit(self):
        phase = [0]
        def handler(tool, args):
            if tool == 'google_drive.search':
                ids = ['old'] if phase[0] == 0 else ['fresh'] if phase[0] == 1 else []
                return {'results': [{'id': key, 'url': 'https://example.test/' + key} for key in ids]}
            return {'content': 'a' * 20000 if args['url'].endswith('old') else 'Reply supersedes waiting.'}
        client = Client(handler)
        s = source('drive', client, content_limit=1)
        cursor = None
        documents = []
        for i in range(20):
            phase[0] = i
            batch = s.poll(cursor)
            if batch is None:
                break
            cursor = batch.cursor
            documents.extend(doc for event in batch.events for doc in event.payload.get('documents', []))
        fresh = [doc for doc in documents if doc['id'] == 'fresh' and doc.get('text')]
        self.assertEqual([doc['text'] for doc in fresh], ['Reply supersedes waiting.'])
        self.assertFalse(json.loads(cursor)['pending_documents'])

    def test_drive_budget_overflow_keeps_all_documents_for_later_polls(self):
        listed = [True]
        expected = {str(i): str(i) * 10000 for i in range(6)}
        def handler(tool, args):
            if tool == 'google_drive.search':
                return {'results': [{'id': key, 'url': 'https://example.test/' + key} for key in expected] if listed[0] else []}
            return {'content': expected[args['url'].rsplit('/', 1)[1]]}
        s = source('drive', Client(handler), content_limit=6)
        recovered = {key: [''] * len(value) for key, value in expected.items()}
        cursor = None
        for _ in range(30):
            batch = s.poll(cursor)
            self.assertIsNotNone(batch)
            cursor = batch.cursor
            listed[0] = False
            for event in batch.events:
                self.assertLess(len(json.dumps(event.payload).encode()), 65536)
                for doc in event.payload.get('documents', []):
                    if 'text' in doc:
                        recovered[doc['id']][doc['content_offset']:doc['content_end']] = doc['text']
            if not json.loads(cursor)['document_contents_pending']:
                break
        self.assertEqual({key: ''.join(value) for key, value in recovered.items()}, expected)
        self.assertFalse(json.loads(cursor)['document_contents_pending'])

    def test_drive_cooldown_defers_churn_and_never_loses_a_later_edit(self):
        from unittest.mock import patch
        clock = [10000]
        state = {'gantt': 'v0', 'notes': 'first'}
        listed = {'gantt', 'notes'}
        def handler(tool, args):
            if tool == 'google_drive.search':
                return {'results': [{'id': key, 'url': 'https://example.test/' + key, 'title': key} for key in sorted(listed)]}
            return {'content': state[args['url'].rsplit('/', 1)[1]]}
        client = Client(handler)
        s = source('drive', client, document_cooldown_seconds=1800)
        cursor, seen = None, []
        def poll():
            nonlocal cursor
            with patch('team_runtime.connected_content.time.time', return_value=clock[0]):
                batch = s.poll(cursor)
            if batch:
                cursor = batch.cursor
                seen.extend((clock[0], d['id'], d.get('text')) for e in batch.events for d in e.payload.get('documents', []))
        poll()
        self.assertEqual(sorted(x[1:] for x in seen), [('gantt', 'v0'), ('notes', 'first')])
        fetches = len(client.calls)
        for step in range(1, 6):
            clock[0] += 300
            state['gantt'] = f'v{step}'
            if step == 1:
                state['notes'] = 'second edit'
            if step == 2:
                listed.discard('notes')
            poll()
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(client.calls) - fetches, 5, 'deferred documents are not fetched')
        clock[0] = 10000 + 1800
        poll()
        self.assertEqual(sorted(x[1:] for x in seen[2:]), [('gantt', 'v5'), ('notes', 'second edit')])
        self.assertFalse(json.loads(cursor)['pending_documents'])

    def test_drive_continues_long_document_after_it_leaves_search_window(self):
        from team_runtime.followups import evidence_units
        text = ('Meeting discussion. ' * 3000) + 'Travel depends on training dates; do not book yet.'
        listed = [True]
        def handler(tool, args):
            if tool == 'google_drive.search':
                return {'results': [{'id': 'meeting', 'url': 'https://example.test/doc', 'title': 'Meeting'}] if listed[0] else []}
            return {'content': text}
        client = Client(handler)
        cursor = None
        recovered = [''] * len(text)
        refs = set()
        for _ in range(30):
            batch = source('drive', client).poll(cursor)
            cursor = batch.cursor
            listed[0] = False
            for event in batch.events:
                self.assertLess(len(json.dumps(event.payload).encode()), 65536)
                for doc in event.payload.get('documents', []):
                    recovered[doc['content_offset']:doc['content_end']] = doc['text']
                units = evidence_units([{'payload': event.payload, 'record_id': 1}])
                for unit in units:
                    self.assertNotIn(unit['ref'], refs)
                    refs.add(unit['ref'])
                    self.assertEqual(unit['origin_ref'], 'drive:file:meeting')
            if not json.loads(cursor)['document_contents_pending']:
                break
        self.assertEqual(''.join(recovered), text)
        self.assertGreater(len(refs), 2)
        self.assertIsNone(source('drive', client).poll(cursor))

    def test_drive_changed_document_restarts_continuation(self):
        text = ['a' * 20000]
        def handler(tool, args):
            if tool == 'google_drive.search':
                return {'results': [{'id': 'meeting', 'url': 'https://example.test/doc'}]}
            return {'content': text[0]}
        s = source('drive', Client(handler))
        first = s.poll(None)
        text[0] = 'Corrected condition.' + 'b' * 20000
        second = s.poll(first.cursor)
        doc = second.events[0].payload['documents'][0]
        self.assertEqual(doc['content_offset'], 0)
        self.assertTrue(doc['text'].startswith('Corrected condition.'))

    def test_expanded_coverage_rescans_previous_window(self):
        client = Client(lambda tool, args: {'emails': [], 'next_page_token': None})
        s = source('gmail', client, continuous_since=1000, coverage_revision=2)
        s.poll(json.dumps({'covered_until': 2000, 'scan': None, 'coverage_revision': 1}))
        self.assertTrue(any('after:1000 ' in args['query'] for tool, args, _ in client.calls))

    def test_slack_thread_pages_continue_next_poll(self):
        def handler(tool, args):
            if tool == 'slack.slack_read_thread':
                return {'messages': 'second page' if args.get('cursor') else 'first page',
                        'pagination_info': 'End of results' if args.get('cursor') else 'cursor: `replies2`'}
            return {'messages': 'thread_ts=123.456', 'pagination_info': 'End of results'}
        client = Client(handler)
        s = source('slack', client, channel_id='C1')
        first = s.poll(None)
        self.assertEqual(json.loads(first.cursor)['threads_pending'], 1)
        second = s.poll(first.cursor)
        self.assertEqual(json.loads(second.cursor)['threads_pending'], 0)
        self.assertTrue(any(args.get('cursor') == 'replies2' for tool, args, _ in client.calls if tool == 'slack.slack_read_thread'))

    def test_all_drive_types_preserve_unreadable_metadata(self):
        def handler(tool, args):
            if tool == 'google_drive.search':
                self.assertIsNone(args['item_type'])
                return {'results': [{'id': 'image', 'mime_type': 'image/png', 'url': 'https://example.test/image'}]}
            self.fail('Binary image content must not be treated as text')
        batch = source('drive', Client(handler), all_file_types=True).poll(None)
        self.assertTrue(batch.events[0].payload['documents'][0]['content_omitted'])

    def test_folder_metadata_is_complete_but_unreadable_document_remains_gap(self):
        from team_runtime.sources import SourceCoverageError
        def handler(tool, args):
            if tool == 'google_drive.search':
                return {'results': [
                    {'id': 'folder', 'mime_type': 'application/vnd.google-apps.folder', 'url': 'https://example.test/folder'},
                    {'id': 'doc', 'mime_type': 'application/vnd.google-apps.document', 'url': 'https://example.test/doc'}]}
            self.assertEqual(args['url'], 'https://example.test/doc')
            raise SourceCoverageError('not readable')
        previous = json.dumps({'digest': 'old', 'sequence': 1, 'unreadable_files': {'folder': 'metadata_only'}})
        batch = source('drive', Client(handler), all_file_types=True).poll(previous)
        state = json.loads(batch.cursor)
        self.assertEqual(state['unreadable_files'], {'doc': 'provider_content_unavailable'})
        self.assertEqual(state['unreadable_file_count'], 1)
        docs = {item['id']: item for item in batch.events[0].payload['documents']}
        self.assertNotIn('content_omitted', docs['folder'])
        self.assertIn('children', docs['folder']['content_status'])
        self.assertTrue(docs['doc']['content_omitted'])

    def test_gmail_pages_continue_and_bodies_are_evidence(self):
        def handler(tool, args):
            if tool == 'gmail.search_emails':
                token = args.get('next_page_token', 'head')
                return {'emails': [{'id': token, 'thread_id': token}], 'next_page_token': {'head':'p2','p2':'p3','p3':None}[token]}
            return {'responses': [{'id': i, 'messages': [{'id': i, 'payload': {'mime_type':'text/plain', 'body':{'content':'Owner Logan; ML integration.'}}}]} for i in args['thread_ids']]}
        client = Client(handler); s = source('gmail', client)
        first = s.poll(None); second = s.poll(first.cursor)
        self.assertEqual(json.loads(first.cursor)['provider_cursor'], 'p3')
        self.assertEqual([c[1].get('next_page_token') for c in client.calls if c[0]=='gmail.search_emails'], [None,'p2',None,'p3'])
        self.assertIn('Owner Logan', repr(first.events))
        self.assertEqual(first.events[0].payload['authority'], 'source_evidence')
        self.assertTrue(all(c[2] == {'expected_email':'user@example.test'} for c in client.calls))

    def test_drive_fetches_each_page_including_historical_page(self):
        def handler(tool, args):
            if tool == 'google_drive.search':
                token = args.get('page_token','head')
                return {'results':[{'id':token,'url':'https://docs.google.com/document/d/'+token,'title':token}], 'next_page_token':'older' if token=='head' else None}
            return {'content':'Current owner and explicit completion state.'}
        client = Client(handler); result = source('drive',client).poll(None)
        self.assertEqual(len(result.events[0].payload['documents']),2)
        self.assertEqual(sum(c[0]=='google_drive.fetch' for c in client.calls),2)
        self.assertTrue(all('text' in d for d in result.events[0].payload['documents']))

    def test_slack_pages_and_thread_expansion(self):
        def handler(tool,args):
            if tool=='slack.slack_read_thread': return {'messages':'reply: complete', 'pagination_info':'End of results'}
            if args.get('cursor'): return {'messages':'older message', 'pagination_info':'End of results'}
            return {'messages':'thread_ts=123.456', 'pagination_info':'More, use cursor: `next`'}
        client=Client(handler); batch=source('slack',client,channel_id='channel').poll(None)
        self.assertIn('older message',batch.events[0].payload['messages']['text'])
        self.assertEqual(batch.events[0].payload['threads'][0]['text'],'reply: complete')
        self.assertTrue(all(c[2]=={'expected_link':'account'} for c in client.calls))

    def test_mime_uses_plain_alternative_and_never_attachment(self):
        p={'parts':[{'mime_type':'text/plain','body':{'content':'body'}},{'mime_type':'text/html','body':{'content':'<p>duplicate</p>'}},{'filename':'credentials','mime_type':'text/plain','body':{'content':'secret attachment'}}]}
        self.assertEqual(body_text(p),'body\n')
        self.assertEqual(body_text({'mime_type':'text/html','body':{'content':'<style>hidden</style><p>ML &amp; data</p>'}}).strip(),'ML & data')

    def test_text_budget_is_json_bounded_and_digest_detects_omitted_change(self):
        b=TextBudget(); first=b.take('長'*100000)
        self.assertLess(len(json.dumps(first)),8500); self.assertTrue(first['truncated'])
        self.assertNotEqual(first['content_sha256'],TextBudget().take('長'*100001)['content_sha256'])
        for _ in range(20): b.take('x'*10000)
        self.assertEqual(b.take('later')['text'],'')

    def test_no_credentials_or_url_tokens_are_retained(self):
        value=redact('api_key=sk-abcdefghijklmnopqrstuvwxyz\nhttps://example.test/?token=secret#fragment')
        self.assertNotIn('abcdefghijklmnopqrstuvwxyz',value); self.assertNotIn('token=secret',value)

    def test_sensitive_mail_body_and_subject_are_not_stored(self):
        def handler(tool, args):
            if tool == 'gmail.search_emails':
                return {'emails':[{'id':'a','thread_id':'t','subject':'Verification code 123456'}]}
            return {'responses':[{'id':'t','messages':[{'id':'a','payload':{'headers':[{'name':'Subject','value':'Verification code 123456'}], 'mime_type':'text/plain','body':{'content':'123456 private'}}}]}]}
        result = source('gmail',Client(handler)).poll(None)
        self.assertNotIn('123456',repr(result.events))
        self.assertTrue(result.events[0].payload['threads'][0]['messages'][0]['sensitive_content_omitted'])

    def test_unchanged_history_rotation_persists_cursor_without_events(self):
        bodies = {'head':'latest','p2':'older','p3':'oldest'}
        def handler(tool,args):
            if tool=='gmail.search_emails':
                key=args.get('next_page_token','head')
                return {'emails':[{'id':key,'thread_id':key}], 'next_page_token':{'head':'p2','p2':'p3','p3':None}[key]}
            return {'responses':[{'id':key,'messages':[{'id':key,'payload':{'mime_type':'text/plain','body':{'content':bodies[key]}}}]} for key in args['thread_ids']]}
        client=Client(handler); s=source('gmail',client)
        first=s.poll(None); second=s.poll(first.cursor)
        self.assertEqual([t['id'] for t in second.events[0].payload['threads']],['p3'])
        restarted=source('gmail',client)
        third=restarted.poll(second.cursor)
        self.assertEqual(third.events,())
        self.assertEqual(json.loads(third.cursor)['provider_cursor'],'p3')
        fourth=restarted.poll(third.cursor)
        self.assertEqual(fourth.events,())
        self.assertNotEqual(fourth.cursor,second.cursor)
        bodies['head']='changed latest'
        fifth=restarted.poll(fourth.cursor)
        self.assertEqual([t['id'] for t in fifth.events[0].payload['threads']],['head'])
        self.assertIn('changed latest',repr(fifth.events))

    def test_drive_metadata_timestamp_change_does_not_emit_content(self):
        value={'timestamp':'one','text':'same body'}
        def handler(tool,args):
            if tool=='google_drive.search':
                return {'results':[{'id':'doc','title':'Title','url':'https://docs.google.com/document/d/doc','updated_at':value['timestamp']}]}
            return {'content':value['text']}
        s=source('drive',Client(handler)); first=s.poll(None)
        value['timestamp']='two'
        self.assertIsNone(s.poll(first.cursor))
        value['text']='new task state'
        self.assertIn('new task state',repr(s.poll(first.cursor).events))

    def test_empty_rotation_batches_commit_without_replay_or_analysis(self):
        import tempfile
        from pathlib import Path
        from team_runtime import TeamRuntime
        def handler(tool,args):
            if tool=='google_drive.search':
                token=args.get('page_token','head')
                return {'results':[{'id':token,'url':'https://docs.google.com/document/d/'+token}], 'next_page_token':{'head':'p2','p2':'p3','p3':None}[token]}
            return {'content':'same body'}
        with tempfile.TemporaryDirectory() as folder:
            runtime=TeamRuntime(Path(folder)/'test.db'); self.addCleanup(runtime.close)
            s=source('drive',Client(handler)); previous=None; accepted=[]
            for _ in range(6):
                batch=s.poll(previous)
                accepted.append(runtime.accept_batch('work','source',previous,batch.cursor,batch.events))
                self.assertEqual(runtime.current_cursor('work','source'),batch.cursor)
                previous=batch.cursor
            self.assertEqual(accepted,[1,1,0,0,0,0])

    def test_provider_cursor_format(self):
        self.assertEqual(next_slack({'pagination_info':'For next page use cursor `abc`'}),'abc')
        self.assertIsNone(next_slack({'pagination_info':'End of results - No more pages available.'}))


if __name__=='__main__': unittest.main()
