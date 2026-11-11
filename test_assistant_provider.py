import json
import unittest
from team_runtime.assistant import AssistantTurn
from team_runtime.assistant_provider import NativeConversationProvider


class NativeProviderReads(unittest.TestCase):
    def turn(self, read):
        return AssistantTurn('c', 'work', {}, 1, 1, True, {}, read)

    def test_missing_evidence_is_retrieved_before_final_answer(self):
        provider = NativeConversationProvider()
        prompts = []
        responses = iter([
            {'reply': 'Checking', 'changes': [], 'action': None, 'reads': [
                {'name': 'team_recall', 'arguments_json': json.dumps({'scope': 'work', 'collection': 'pending_events'})}]},
            {'reply': 'The original says Indigo-7', 'changes': [], 'action': None, 'reads': [], 'evidence_refs': ['original']}])
        def execute(prompt, schema):
            prompts.append(prompt)
            return next(responses)
        provider._execute = execute
        calls = []
        def read(name, arguments):
            calls.append((name, arguments))
            return {'text': 'Indigo-7', 'evidence_ref': 'original'}
        result = provider.respond(self.turn(read))
        self.assertEqual(len(calls), 1)
        self.assertIn('Indigo-7', prompts[1])
        self.assertNotIn('reads', result)

    def test_read_scope_cannot_escape_conversation(self):
        provider = NativeConversationProvider()
        outputs = iter([
            {'reply': 'Checking', 'changes': [], 'action': None, 'reads': [
                {'name': 'team_context', 'arguments_json': '{"scope":"other"}'}]},
            {'reply': 'Unavailable', 'changes': [], 'action': None, 'reads': [], 'evidence_refs': []}])
        provider._execute = lambda prompt, schema: next(outputs)
        provider.respond(self.turn(lambda *args: self.fail('cross-scope read')))
        self.assertEqual(provider.last_reads[0]['result'], {'error': 'ValueError'})

    def test_read_budget_stops_without_applying_any_change(self):
        provider = NativeConversationProvider()
        provider._execute = lambda prompt, schema: {'reply': 'Checking', 'changes': [], 'action': None,
            'reads': [{'name': 'team_context', 'arguments_json': '{"scope":"work"}'}]}
        with self.assertRaisesRegex(ValueError, 'budget'):
            provider.respond(self.turn(lambda *args: {}))
        self.assertEqual(len(provider.last_reads), 3)


if __name__ == '__main__':
    unittest.main()
