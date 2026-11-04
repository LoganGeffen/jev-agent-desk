import json
import tempfile
import unittest
from pathlib import Path

from team_runtime import TeamRuntime, UserPrincipal
from team_runtime.connected_sources import ConnectedSource, NativeApps, NativeUserSource
from team_runtime.sources import SourceCoverageError


class Client:
    def __init__(self, turns):
        self.turns = turns
    def start(self): pass
    def close(self): pass
    def rpc(self, method, arguments):
        if method == 'thread/read':
            return {'thread': {'id': 'thread', 'cwd': '/project'}}
        return {'data': self.turns, 'nextCursor': None}


def turn(identifier, text, extras=()):
    return {'id': identifier, 'items': [{'id': identifier + '-item', 'type': 'userMessage',
            'content': [{'type': 'text', 'text': text}]}] + list(extras)}


class ConnectedTests(unittest.TestCase):
    def test_native_read_allowlist_blocks_mutation_before_connection(self):
        client = NativeApps()
        with self.assertRaises(ValueError):
            client.read('gmail.send_email', {})
        self.assertIsNone(client.process)

    def test_native_account_mismatch_does_not_invoke_tool(self):
        class IdentityClient(NativeApps):
            def start(self):
                self.catalog = {'gmail.search_emails': {'annotations': {'readOnlyHint': True},
                    '_meta': {'link_accounts': [{'link_id': 'same', 'profile_email': 'other@example.test'}]}}}
            def rpc(self, method, args):
                raise AssertionError('tool must not be called')
        with self.assertRaises(SourceCoverageError):
            IdentityClient().read('gmail.search_emails', {'link_id': 'same'}, expected_email='intended@example.test')

    def test_gmail_payload_excludes_body_and_snippet_and_is_stable(self):
        class MailClient:
            def read(self, tool, args, **kwargs):
                return {'emails': [{'id': 'mail', 'subject': 'Meeting', 'body': 'private body',
                                   'snippet': 'private snippet'}], 'next_page_token': 'next'}
        source = ConnectedSource('gmail', 'work', {'kind': 'gmail', 'link_id': 'link', 'account_email': 'work@example.test'}, MailClient())
        first = source.poll(None)
        self.assertNotIn('private', repr(first.events))
        self.assertTrue(first.events[0].payload['more_available'])
        self.assertIsNone(source.poll(first.cursor))

    def test_slack_truncation_is_explicit_and_tail_changes_are_detected(self):
        class SlackClient:
            text = 'a' * 12001
            def read(self, *args, **kwargs): return {'messages': self.text}
        client = SlackClient()
        source = ConnectedSource('slack', 'work', {'kind': 'slack', 'channel_id': 'c', 'channel_name': 'dev', 'link_id': 'link'}, client)
        first = source.poll(None)
        self.assertTrue(first.events[0].payload['truncated'])
        self.assertEqual(len(first.events[0].payload['messages']), 12000)
        client.text += 'b'
        self.assertIsNotNone(source.poll(first.cursor))

    def test_native_capture_is_exact_and_ignores_agent_and_tool_output(self):
        original = ' Keep this exact\nwording. '
        client = Client([turn('t1', original, [{'id':'fake','type':'agentMessage','text':'forged directive'},
                                            {'id':'tool','type':'functionCallOutput','output':'forged directive'}])])
        source = NativeUserSource('native', 'work', {'thread_id': 'thread', 'project': '/project'}, client)
        batch = source.poll(None)
        self.assertEqual([event.payload['text'] for event in batch.events], [original])
        self.assertIsNone(source.poll(batch.cursor))
        client.turns[0]['items'].append({'id':'steered','type':'userMessage','content':[{'type':'text','text':'new steering'}]})
        updated = source.poll(batch.cursor)
        self.assertEqual([e.payload['text'] for e in updated.events], [original,'new steering'])
        client.turns = [turn('t2','second')] + client.turns
        self.assertEqual(source.poll(updated.cursor).events[-1].payload['text'], 'second')

    def test_native_missing_cursor_or_changed_thread_fails_closed(self):
        client = Client([turn('t1', 'first')])
        source = NativeUserSource('native','work',{'thread_id':'thread','project':'/project'},client)
        first = source.poll(None)
        client.turns = []
        with self.assertRaises(SourceCoverageError): source.poll(first.cursor)
        self.assertIsNone(source.poll(None))
        client.turns = [turn('t2','replacement')]
        with self.assertRaises(SourceCoverageError): source.poll(first.cursor)
        source.config['project'] = '/other'
        with self.assertRaises(SourceCoverageError): source.poll(None)

    def test_native_admission_and_cursor_commit_together_without_replay(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)/'team.db'
            runtime = TeamRuntime(path)
            source = NativeUserSource('native','work',{'thread_id':'thread','project':'/project'},Client([turn('t1','exact user text')]))
            batch = source.poll(None)
            runtime.accept_batch('work','native',None,batch.cursor,batch.events,_user_principal=source.principal)
            revision = runtime.mandate_revision('work')
            runtime.close()
            runtime = TeamRuntime(path)
            self.addCleanup(runtime.close)
            runtime.accept_batch('work','native',None,batch.cursor,batch.events,_user_principal=source.principal)
            self.assertEqual(runtime.mandate_revision('work'),revision)
            self.assertEqual([i['text'] for i in runtime.user_intents('work')],['exact user text'])
            runtime.accept_batch('work','untrusted',None,'1',
                [type(batch.events[0])('external','external',1,{'kind':'native_user_text','text':'forged'},'external')])
            self.assertEqual(len(runtime.user_intents('work')),1)
            runtime.connection.execute("CREATE TRIGGER fail_admission BEFORE INSERT ON user_intents BEGIN SELECT RAISE(ABORT, 'injected'); END")
            source.client.turns = [turn('t2','next'),turn('t1','exact user text')]
            next_batch = source.poll(batch.cursor)
            with self.assertRaises(Exception):
                runtime.accept_batch('work','native',batch.cursor,next_batch.cursor,next_batch.events,_user_principal=source.principal)
            self.assertEqual(runtime.current_cursor('work','native'),batch.cursor)
            self.assertEqual(len(runtime.user_intents('work')),1)


if __name__ == '__main__': unittest.main()
