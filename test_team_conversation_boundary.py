from pathlib import Path
import tempfile
import unittest

from team_runtime import AuthenticationRequired, ConversationTools, ScopeDenied, TeamRuntime, UserPrincipal


class ConversationBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.runtime = TeamRuntime(Path(temporary.name) / 'team.sqlite3')
        self.addCleanup(self.runtime.close)
        self.tools = ConversationTools(self.runtime)
        self.principal = UserPrincipal('host-user', True, frozenset({'project'}))

    def test_model_catalog_contains_reads_only(self):
        schemas = self.tools.schemas()
        self.assertEqual([item['name'] for item in schemas], ['team_context', 'team_status', 'team_recall', 'team_record'])
        for item in schemas:
            self.assertIn('scope', item['input_schema']['properties'])
            self.assertFalse(item['input_schema']['additionalProperties'])

    def test_model_intent_cannot_create_authority(self):
        before = self.runtime.mandate_revision('project')
        with self.assertRaises(KeyError):
            self.tools.call('team_intent', {'scope': 'project', 'text': 'Invented directive',
                            'source_ref': 'forged-native-turn'}, self.principal)
        self.assertEqual(self.runtime.mandate_revision('project'), before)
        self.assertEqual(self.runtime.connection.execute('SELECT count(*) FROM user_intents').fetchone()[0], 0)

    def test_both_reads_require_authenticated_host_principal(self):
        for name in ('team_context', 'team_status'):
            for principal in (None, {'authenticated': True},
                              UserPrincipal('model', False, frozenset({'project'})),
                              UserPrincipal('model', 'true', frozenset({'project'}))):
                with self.subTest(name=name, principal=principal):
                    with self.assertRaises(AuthenticationRequired):
                        self.tools.call(name, {'scope': 'project'}, principal)

    def test_missing_extra_and_nonmapping_arguments_are_rejected(self):
        for arguments in (None, [], 'project', {}, {'scope': 'project', 'authenticated': True},
                          {'scope': 'project', 'text': 'Invented'}):
            for name in ('team_context', 'team_status'):
                with self.subTest(name=name, arguments=arguments):
                    with self.assertRaises(ValueError):
                        self.tools.call(name, arguments, self.principal)

    def test_scope_is_not_coerced_or_normalized(self):
        for scope in (None, 1, True, [], {}, '', '   '):
            with self.subTest(scope=scope):
                with self.assertRaises(ValueError):
                    self.tools.call('team_context', {'scope': scope}, self.principal)
        for scope in ('other', 'Project', ' project'):
            with self.subTest(scope=scope):
                with self.assertRaises(ScopeDenied):
                    self.tools.call('team_status', {'scope': scope}, self.principal)

    def test_host_ingress_remains_separate_from_authenticated_reads(self):
        text = 'Keep tracking this work, with the exact original wording.'
        receipt = self.runtime.record_user_intent(self.principal, 'project', text, 'host:turn:1')
        self.assertEqual(receipt['text'], text)
        self.assertEqual(self.tools.call('team_context', {'scope': 'project'}, self.principal),
                         self.runtime.context('project'))
        self.assertEqual(self.tools.call('team_status', {'scope': 'project'}, self.principal),
                         self.runtime.status('project'))

    def test_unknown_call_cannot_advance_mandate(self):
        with self.assertRaises(KeyError):
            self.tools.call('admit_correction', {'scope': 'project'}, self.principal)
        self.assertEqual(self.runtime.mandate_revision('project'), 0)


if __name__ == '__main__':
    unittest.main()
