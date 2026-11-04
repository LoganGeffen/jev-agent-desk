import json
from pathlib import Path
import tempfile
import subprocess
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from team_runtime.rollover_packet import HandoffHost, OPTIONS


THREAD = '00000000-0000-4000-8000-000000000001'
OTHER = '00000000-0000-4000-8000-000000000002'


class PacketHostTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = {'project': str(self.root), 'tmux': '/exact/socket,1,0',
            'source_pane': '%1', 'thread_id': THREAD, 'objective': 'Continue naturally',
            'authorization_ref': 'host:turn:authorized', 'memory_sockets': {}}
        self.host = HandoffHost(self.config)
        self.host.proc_root = self.root/'proc'
        self.binding = {'pane': '%1', 'thread_id': THREAD, 'generation': 1}

    def process(self, pid, thread=THREAD, source='cli', project=None, children=''):
        p = self.host.proc_root/str(pid)
        (p/'task'/str(pid)).mkdir(parents=True)
        (p/'task'/str(pid)/'children').write_text(children)
        (p/'stat').write_text(f'{pid} (codex test) ' + ' '.join(['S']+['0']*18+['123']+['0']*3))
        (p/'comm').write_text('codex')
        (p/'cmdline').write_bytes(b'/bin/codex\0')
        (p/'fd').mkdir()
        log = self.root/'.codex/sessions'/f'rollout-{thread}.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': thread,
            'cwd': str(project or self.root), 'source': source}})+'\n')
        (p/'fd'/'1').symlink_to(log)
        return p

    def test_exact_pane_fd_identity_ignores_native_subagents(self):
        self.process(10, children='11')
        self.process(11, OTHER, source={'subagent': {'thread_spawn': {'parent_thread_id': THREAD}}})
        self.host._tmux = lambda *args: '10'
        result = self.host.inspect_successor('%1')
        self.assertEqual(result['thread_id'], THREAD)
        self.assertEqual(result['pane_pid'], 10)
        self.assertEqual(result['process_start'], 123)

    def test_wrong_project_or_ambiguous_cli_identity_is_rejected(self):
        self.process(10, project=self.root/'other')
        self.host._tmux = lambda *args: '10'
        with self.assertRaises(ValueError): self.host.inspect_successor('%1')
        self.process(11, OTHER)
        (self.host.proc_root/'10/task/10/children').write_text('11')
        with self.assertRaises(ValueError): self.host.inspect_successor('%1')

    def test_launch_restores_source_focus_even_on_uncertain_failure(self):
        seen = []
        self.host.focus = lambda pane: seen.append(pane)
        self.host._call = lambda *a, **k: (_ for _ in ()).throw(TimeoutError('uncertain'))
        with self.assertRaises(TimeoutError): self.host.launch(self.root, self.binding)
        self.assertEqual(seen, ['%1'])

    def test_installed_launcher_cannot_focus_an_unverified_successor(self):
        seen=[]
        self.host.focus=seen.append
        def call(*args,**kwargs):
            shim=Path(kwargs['environment']['PATH'].split(':',1)[0])/'tmux'
            subprocess.run([str(shim),'select-pane','-t','%does-not-exist'],check=True)
            return {'successor_pane':'%2'}
        self.host._call=call
        self.assertEqual(self.host.launch(self.root,self.binding),{'successor_pane':'%2'})
        self.assertEqual(seen,['%1'])

    def test_receipt_errors_are_not_readiness(self):
        self.host._call = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('rejected'))
        self.assertFalse(self.host.receipt(self.root))

    def test_launch_recovery_requires_exact_reciprocal_pair(self):
        (self.root/'HANDOFF.json').write_text(json.dumps({'handoff_id':'handoff'}))
        current=dict(zip(OPTIONS,('handoff','source',str(self.root),'%2')))
        peer=dict(zip(OPTIONS,('handoff','successor',str(self.root),'%1')))
        self.host._tmux=lambda *args: (current if args[3]=='%1' else peer)[args[-1]]
        self.host.inspect_successor=lambda *args,**kwargs: {'thread_id':THREAD}
        focused=[]
        self.host.focus=focused.append
        self.assertEqual(self.host.recover_launch(self.root,self.binding),{'successor_pane':'%2'})
        self.assertEqual(focused,['%1'])
        peer['@agent_handoff_id']='other'
        self.assertIsNone(self.host.recover_launch(self.root,self.binding))

    def test_readiness_rechecks_project_and_live_memory(self):
        self.config['memory_sockets']={'work':'/private/work.sock'}
        endpoints={'project':str(self.root),'git_head':'head','memory_sockets':self.config['memory_sockets']}
        (self.root/'MEMORY_ENDPOINTS.json').write_text(json.dumps(endpoints))
        with patch('team_runtime.rollover_packet.subprocess.run',return_value=SimpleNamespace(stdout='head\n')):
            with patch('team_runtime.mcp.request',side_effect=lambda path,scope,tool:{'scope':scope}) as read:
                self.host.validate_context(self.root)
                self.assertEqual(read.call_count,2)
            with patch('team_runtime.mcp.request',return_value={'scope':'other'}):
                with self.assertRaises(ValueError): self.host.validate_context(self.root)
        with patch('team_runtime.rollover_packet.subprocess.run',return_value=SimpleNamespace(stdout='changed\n')):
            with self.assertRaises(ValueError): self.host.validate_context(self.root)

    def test_busy_source_cannot_prepare_a_handoff_packet(self):
        with self.assertRaises(ValueError):
            self.host.prepare(self.binding,{'idle':False},self.root/'packet')
        self.assertFalse((self.root/'packet').exists())

    def test_unverified_pair_cannot_be_detached(self):
        values = dict(zip(OPTIONS, ('handoff', 'successor', str(self.root), '%0')))
        commands = []
        def tmux(*args):
            commands.append(args)
            return values[args[-1]]
        self.host._tmux = tmux
        self.host.receipt = lambda directory: False
        with self.assertRaises(ValueError): self.host.release_pair(self.binding)
        self.assertFalse(any(c[0]=='set-option' for c in commands))

    def test_validated_pair_is_released_without_killing_either_pane(self):
        (self.root/'ACTIVE.json').write_text(json.dumps({'binding': self.binding}))
        current = dict(zip(OPTIONS, ('handoff', 'successor', str(self.root), '%0')))
        peer = dict(zip(OPTIONS, ('handoff', 'source', str(self.root), '%1')))
        changes = []
        def tmux(*args):
            if args[0]=='show-option':
                return (current if args[3]=='%1' else peer)[args[-1]]
            changes.append(args)
            return ''
        self.host._tmux = tmux
        self.host.receipt = lambda directory: True
        self.host.inspect_successor = lambda *a, **k: {'thread_id': THREAD}
        self.assertTrue(self.host.release_pair(self.binding))
        self.assertEqual(len(changes), 8)
        self.assertTrue(all(change[0]=='set-option' for change in changes))
        self.assertTrue((self.root/'PAIR_RELEASE.json').exists())
        self.assertEqual(self.host._prior_handoffs, [str(self.root)])


if __name__ == '__main__': unittest.main()
