import json
import uuid
from unittest.mock import Mock, patch

from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from minecraft_bridge import MinecraftBridge
from test_jarvis_tools import DisposableDesk


class MinecraftBridgeTests(DisposableDesk):
    def setUp(self):
        super().setUp()
        self.bridge = MinecraftBridge(self.app, 'http://127.0.0.1:12345', 'ws://127.0.0.1:12346', 0)
        self.addCleanup(lambda: self.bridge.stop() if self.bridge else None)
        self.initial = self.bridge.snapshot()
        self.agent = next(agent['id'] for agent in self.initial['agents'] if agent['name'] == 'Dog Data')

    def body(self, kind, **fields):
        return {'v': 1, 'type': kind, 'id': str(uuid.uuid4()), 'sessionId': self.bridge.session_id,
                'agentId': self.agent, **fields}

    def publish(self, text='A completed reply.', turn=None):
        target = self.targets['Dog Data']
        p = self.app.validate_pane(target['tab'], target['pane'], target['identity'])
        turn = turn or 'reply-' + p['thread_id']
        self.app.attention.observe({'window_id': self.targets['Dog Data']['tab'],
            'pane_id': p['id'], **{k: p[k] for k in ('provider', 'thread_id', 'process')}},
            {'turns': [{'id': turn, 'status': 'completed', 'items': [
                {'type': 'agentMessage', 'phase': 'final_answer', 'text': text}]}],
             'activity': {'state': 'ready', 'turn_id': turn}})

    def test_work_reply_input_unknown_and_identity_replacement(self):
        tabs = self.app.observe()['tabs']
        target = next(t for t in tabs if t['name'] == 'Dog Data')['panes'][0]
        with patch.object(self.app, 'observe', side_effect=lambda: {'tabs': tabs}):
            target['state'] = 'working'
            working = next(a for a in self.bridge.snapshot()['agents'] if a['id'] == self.agent)
            self.assertEqual((working['state'], working['station']), ('thinking', 'desk'))
            target['state'] = 'ready'
            self.publish()
            reply = next(a for a in self.bridge.snapshot()['agents'] if a['id'] == self.agent)
            self.assertEqual((reply['state'], reply['station'], reply['activity']),
                             ('waiting_user', 'user', 'Reply ready'))
            target['state'] = 'needs_you'
            waiting = next(a for a in self.bridge.snapshot()['agents'] if a['id'] == self.agent)
            self.assertEqual(waiting['activity'], 'Needs your input')
            for state in ('unknown', 'working', 'stopped', 'failed'):
                target['state'] = state
                current = next(a for a in self.bridge.snapshot()['agents'] if a['id'] == self.agent)
                self.assertEqual(current['station'], 'desk')
                self.assertNotEqual(current['state'], 'done')
            target['identity'] = 'replaced'
            replacement = self.bridge.snapshot()
            self.assertNotIn(self.agent, [a['id'] for a in replacement['agents']])
            with self.assertRaisesRegex(ValueError, 'no longer attached'):
                self.bridge.dispatch(self.body('desk.send', requestId=str(uuid.uuid4()), text='no', source='voice'), {})

    def test_websocket_exact_recipient_literal_delivery_and_duplicate(self):
        self.app.evaluate = Mock(side_effect=AssertionError('Do not interpret literal input'))
        self.app.focus(self.targets['Notes']['tab'])
        port = self.bridge.start()
        with connect(f'ws://127.0.0.1:{port}') as client:
            client.send(json.dumps({'v': 1, 'type': 'hello', 'protocol': 1, 'client': 'mod'}))
            snapshot = json.loads(client.recv(timeout=3))
            self.assertEqual(snapshot['type'], 'snapshot')
            self.assertEqual(snapshot['desk']['sessionId'], self.bridge.session_id)
            text = '  Tell Controller: keep this here.\nCafé 🐕  '
            body = self.body('desk.send', requestId=str(uuid.uuid4()), text=text, source='voice')
            for _ in range(2):
                client.send(json.dumps(body))
                while True:
                    result = json.loads(client.recv(timeout=3))
                    if result['type'] == 'ack':
                        break
                self.assertTrue(result['ok'], result)
                self.assertEqual(result['result']['delivery'], 'submitted')
                self.assertIn('not complete', result['result']['text'])
            self.assertEqual(self.received('Dog Data').count(text.replace('\n', '\r').encode()), 1)
            self.assertFalse((self.root / 'Controller.input').exists())
            self.assertEqual(self.app.observe()['selected'], self.targets['Notes']['tab'])
            self.app.evaluate.assert_not_called()

    def test_uncertain_delivery_survives_restart_without_replay(self):
        body = self.body('desk.send', requestId=str(uuid.uuid4()), text='once', source='typed')
        with patch('server.send_message', side_effect=RuntimeError('lost receipt')) as send:
            first = self.bridge.dispatch(body, {})
            self.assertEqual(first['delivery'], 'uncertain')
            self.bridge.stop()
            self.bridge = MinecraftBridge(self.app, 'http://127.0.0.1:12345', 'ws://127.0.0.1:12346', 0)
            self.bridge.snapshot()
            with self.assertRaisesRegex(ValueError, 'connection changed'):
                self.bridge.dispatch(body, {})
            body['sessionId'] = self.bridge.session_id
            self.assertEqual(self.bridge.dispatch(body, {}), first)
            send.assert_called_once()
            with self.assertRaisesRegex(ValueError, 'different input'):
                self.bridge.dispatch({**body, 'text': 'changed'}, {})

    def test_interrupted_ledger_entry_is_uncertain(self):
        request = str(uuid.uuid4())
        self.bridge.db.execute('INSERT INTO sends VALUES (?, ?, NULL)',
                               (request, json.dumps([self.agent, 'pending', 'voice'])))
        self.bridge.db.commit()
        self.bridge.stop()
        self.bridge = MinecraftBridge(self.app, 'http://127.0.0.1:12345', 'ws://127.0.0.1:12346', 0)
        self.bridge.snapshot()
        with patch.object(self.app, 'submit_literal') as send:
            result = self.bridge.dispatch(self.body('desk.send', requestId=request, text='pending', source='voice'), {})
            self.assertEqual(result['delivery'], 'uncertain')
            send.assert_not_called()

    def test_original_and_exact_playback_acknowledgement(self):
        self.publish('Original **words**.\nSecond line.')
        playbacks = {}
        reply = self.bridge.dispatch(self.body('desk.reply', mode='original'), playbacks)
        self.assertEqual(reply['original'], 'Original **words**.\nSecond line.')
        self.assertEqual(reply['text'], reply['original'])
        self.assertEqual(len(self.app.attention.view(self.app.observe()['tabs'])), 1)
        heard = self.body('desk.heard', playbackId=reply['playbackId'], replyId=reply['replyId'])
        with self.assertRaises(ValueError):
            self.bridge.dispatch(heard, {})
        self.assertEqual(self.bridge.dispatch(heard, playbacks), {'heard': True})
        self.assertEqual(self.app.attention.view(self.app.observe()['tabs']), [])

    def test_cancel_and_new_reply_invalidate_old_audio(self):
        self.publish()
        playbacks = {}
        first = self.bridge.dispatch(self.body('desk.reply'), playbacks)
        self.bridge.dispatch(self.body('desk.cancel'), playbacks)
        with self.assertRaises(ValueError):
            self.bridge.dispatch(self.body('desk.heard', playbackId=first['playbackId'], replyId=first['replyId']), playbacks)
        second = self.bridge.dispatch(self.body('desk.reply'), playbacks)
        self.publish('A newer reply.', 'new-turn')
        with self.assertRaisesRegex(ValueError, 'newer reply'):
            self.bridge.dispatch(self.body('desk.heard', playbackId=second['playbackId'], replyId=second['replyId']), playbacks)
        self.assertEqual(self.app.attention.view(self.app.observe()['tabs'])[0]['text'], 'A newer reply.')

    def test_required_input_stays_pending_after_hearing(self):
        self.publish('Which sample should I run?')
        self.app.evaluate = Mock(side_effect=lambda payload: {'answers': {
            key: {'choice': 'input'} for key in payload['questions']}})
        playbacks = {}
        with patch.dict('os.environ', {'TYPESAFE_API_KEY': 'synthetic-test'}):
            reply = self.bridge.dispatch(self.body('desk.reply'), playbacks)
        self.bridge.dispatch(self.body('desk.heard', playbackId=reply['playbackId'], replyId=reply['replyId']), playbacks)
        snapshot = self.bridge.snapshot()
        current = next(a for a in snapshot['agents'] if a['id'] == self.agent)
        self.assertEqual((current['activity'], current['station']), ('Needs your input', 'user'))
        self.app.evaluate.assert_called_once()

    def test_auto_readback_requires_exact_request_reply_provenance(self):
        self.publish()
        item = self.app.attention.view(self.app.observe()['tabs'])[0]
        request = str(uuid.uuid4())
        notice = {**item, 'request_id': 'minecraft:' + request}
        self.app.reply_watch.notices.append(notice)
        session = next(s for s in self.bridge.snapshot()['deskSessions'] if s['agentId'] == self.agent)
        self.assertEqual(session['replyRequestId'], request)
        with self.assertRaisesRegex(ValueError, 'no longer current'):
            self.bridge.dispatch(self.body('desk.reply', replyId='stale'), {})
        notice['text'] = 'An unrelated later turn'
        session = next(s for s in self.bridge.snapshot()['deskSessions'] if s['agentId'] == self.agent)
        self.assertNotIn('replyRequestId', session)

    def test_identity_change_during_rendition_cannot_return_old_reply(self):
        self.publish()
        def render(*args):
            self.publish('Replacement text.', 'replacement')
            return {'text': 'Stale rendition'}
        with patch.object(self.app.readbacks, 'render', side_effect=render):
            with self.assertRaisesRegex(ValueError, 'reply changed'):
                self.bridge.dispatch(self.body('desk.reply', mode='spoken'), {})

    def test_native_only_handshake_and_unsupported_actions(self):
        port = self.bridge.start()
        for origin in ('null', 'http://127.0.0.1:12345', 'https://example.com'):
            with self.assertRaises(InvalidStatus):
                with connect(f'ws://127.0.0.1:{port}', origin=origin):
                    pass
        with self.assertRaises(InvalidStatus):
            with connect(f'ws://127.0.0.1:{port}', additional_headers={'Host': 'evil.example'}):
                pass
        with patch.object(self.app, 'submit_literal') as send:
            for kind in ('agent.message', 'goal.submit', 'agent.stop', 'decision.answer'):
                with self.assertRaisesRegex(ValueError, 'unavailable'):
                    self.bridge.dispatch(self.body(kind, text='anything'), {})
            send.assert_not_called()
