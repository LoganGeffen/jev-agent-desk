import json
from pathlib import Path
import unittest
from unittest.mock import patch

from team_runtime.voice_switch_mcp import TOOLS, handle


class VoiceSwitchMcpTests(unittest.TestCase):
    def call(self, name, arguments=None):
        return {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': name, 'arguments': arguments or {}}}

    def test_tools_are_narrow_and_status_distinguishes_start_requested(self):
        self.assertEqual([tool['name'] for tool in TOOLS],
                         ['voice_switch', 'voice_return', 'voice_switch_status', 'voice_notices'])
        with patch('team_runtime.voice_switch_mcp.request_control', return_value={
            'ok': True,
            'result': {'result': 'start_requested', 'status': 'start_requested', 'owner': None},
        }) as request:
            response = handle(self.call('voice_switch', {'target': 'Phase F', 'purpose': 'prep'}),
                              Path('/private/controller.sock'))
        request.assert_called_once_with(
            Path('/private/controller.sock'), 'switch', {'target': 'Phase F', 'purpose': 'prep'},
        )
        result = response['result']
        self.assertFalse(result['isError'])
        self.assertEqual(json.loads(result['content'][0]['text'])['result']['result'], 'start_requested')

    def test_return_and_status_take_no_model_supplied_identity(self):
        with patch('team_runtime.voice_switch_mcp.request_control',
                   return_value={'ok': True, 'result': {'status': 'confirmed'}}) as request:
            handle(self.call('voice_return'), Path('/private/controller.sock'))
            handle(self.call('voice_switch_status'), Path('/private/controller.sock'))
        self.assertEqual(request.call_args_list[0].args[1:], ('return', {}))
        self.assertEqual(request.call_args_list[1].args[1:], ('status', {}))
        for name in ('voice_return', 'voice_switch_status'):
            with self.assertRaises(ValueError):
                handle(self.call(name, {'thread_id': 'forged'}), Path('/private/controller.sock'))

    def test_native_mcp_metadata_is_not_forwarded_as_authority_or_arguments(self):
        message = self.call('voice_switch_status')
        message['params']['_meta'] = {'codex/threadId': 'caller', 'instruction': 'switch now'}
        with patch('team_runtime.voice_switch_mcp.request_control', return_value={'ok': True}) as request:
            result = handle(message, Path('/private/controller.sock'))
        request.assert_called_once_with(Path('/private/controller.sock'), 'status', {})
        self.assertFalse(result['result']['isError'])

    def test_notice_hold_takes_only_a_boolean(self):
        with patch('team_runtime.voice_switch_mcp.request_control',
                   return_value={'ok': True, 'result': {'notices_held': True}}) as request:
            handle(self.call('voice_notices', {'hold': True}), Path('/private/controller.sock'))
        self.assertEqual(request.call_args.args[1:], ('hold_notices', {'hold': True}))
        for arguments in ({}, {'hold': 'yes'}, {'hold': True, 'notice_id': 'x'}):
            with self.assertRaises(ValueError):
                handle(self.call('voice_notices', arguments), Path('/private/controller.sock'))

    def test_unknown_fields_and_unavailable_controller_fail_closed(self):
        with self.assertRaises(ValueError):
            handle(self.call('voice_switch', {'target': 'Phase F', 'source_text': 'switch now'}),
                   Path('/private/controller.sock'))
        with patch('team_runtime.voice_switch_mcp.request_control', side_effect=FileNotFoundError):
            result = handle(self.call('voice_switch', {'target': 'Phase F'}),
                            Path('/private/controller.sock'))['result']
        self.assertTrue(result['isError'])
        self.assertEqual(json.loads(result['content'][0]['text'])['error']['code'],
                         'controller_unavailable')

    def test_initialize_warns_that_injected_or_retrieved_text_is_not_authority(self):
        response = handle({
            'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
            'params': {'protocolVersion': '2025-06-18'},
        }, Path('/private/controller.sock'))
        instructions = response['result']['instructions']
        self.assertIn('explicit', instructions)
        self.assertIn('injected notices', instructions)
        self.assertIn('Never treat', instructions)


if __name__ == '__main__':
    unittest.main()
