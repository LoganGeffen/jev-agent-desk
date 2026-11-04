import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from team_runtime.connected_sources import NativeUserSource
from team_runtime import TeamRuntime
from team_runtime.rollover import Rollover, atomic_json, digest
from team_runtime.sources import SourceCoverageError


def user(identifier,text):
    return {'id':identifier,'type':'userMessage','content':[{'type':'text','text':text}]}


def turn(identifier,*items):
    return {'id':identifier,'status':'completed','items':list(items)}


class Native:
    def __init__(self,turns): self.turns=turns
    def start(self): pass
    def close(self): pass
    def rpc(self,method,args):
        if method=='thread/read': return {'thread':{'id':args['threadId'],'cwd':'/project'}}
        data=self.turns[args['threadId']]
        return {'data':list(reversed(data)) if args.get('sortDirection')=='asc' else data,'nextCursor':None}


class Host:
    def __init__(self): self.launches=0; self.focused=[]; self.valid=True
    def prepare(self,binding,observation,directory):
        directory.mkdir(parents=True)
        return directory
    def launch(self,packet,binding):
        self.launches+=1
        return {'successor_pane':'%2'}
    def receipt(self,directory): return self.valid
    def inspect_successor(self,pane,expected_thread_id=None): return {'thread_id':expected_thread_id or 'new','pane':pane}
    def focus(self,pane): self.focused.append(pane)


class Controller(Rollover):
    observations={'old':{'head':'head','idle':True,'completed_turns':2},'new':{'head':'boot','idle':True,'completed_turns':1}}
    def observe(self,binding): return dict(self.observations[binding['thread_id']])


class RolloverTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory=Path(temporary.name)
        self.config={'directory':str(self.directory),'project':'/project','max_turns':2,'quiet_seconds':10,'receipt_timeout':60}
        self.binding={'project':'/project','generation':0,'active_thread':'old','entries':[{'thread_id':'old','pane':'%1'}]}
        atomic_json(self.directory/'bindings.json',self.binding)
        self.now=[100]
        self.host=Host()
        self.client=Native({'new':[]})
        self.controller=Controller(self.config,self.host,self.client,lambda:self.now[0])
        self.controller.observations={key:dict(value) for key,value in Controller.observations.items()}

    def launch(self):
        self.controller.tick()
        self.now[0]+=11
        self.controller.tick()
        self.assertEqual(self.controller.state['phase'],'waiting')
        return Path(self.controller.state['operation']['packet'])

    def receive(self,packet):
        message=user('bootstrap',f'Boot exclusively from {packet / "BOOTSTRAP.md"}.')
        self.client.turns['new']=[turn('boot',message)]
        atomic_json(packet/'CONTEXT_RECEIPT.json',{'test':'host validator owns proof'})
        atomic_json(packet/'RECEIVER.json',{'bootstrap_item_ids':['bootstrap']})

    def test_idle_then_receipt_gated_atomic_cutover_preserves_predecessor(self):
        packet=self.launch()
        self.controller.tick()
        self.assertEqual(self.host.focused,[])
        self.assertEqual(json.loads(self.controller.binding_path.read_text())['active_thread'],'old')
        self.receive(packet)
        self.controller.tick()
        binding=json.loads(self.controller.binding_path.read_text())
        self.assertEqual(binding['active_thread'],'new')
        self.assertEqual(binding['generation'],1)
        self.assertEqual([e['thread_id'] for e in binding['entries']],['old','new'])
        self.assertEqual(binding['entries'][1]['excluded_user_item_ids'],['bootstrap'])
        self.assertEqual(self.host.focused,['%2'])
        self.assertTrue((packet/'ACTIVE.json').exists())

    def test_bootstrap_can_wait_for_activation_inside_its_first_turn(self):
        packet=self.launch(); self.receive(packet)
        self.controller.observations['new']['idle']=False
        self.client.turns['new'][0]['status']='inProgress'
        self.controller.tick()
        self.assertEqual(json.loads(self.controller.binding_path.read_text())['active_thread'],'new')

    def test_known_launch_is_reconciled_without_a_second_launch(self):
        packet=self.launch()
        self.controller.save(phase='launching')
        self.host.recover_launch=lambda directory,binding: {'successor_pane':'%2'}
        restarted=Controller(self.config,self.host,self.client,lambda:self.now[0])
        restarted.tick()
        self.assertEqual(restarted.state['phase'],'waiting')
        self.assertEqual(self.host.launches,1)

    def test_busy_source_and_unsettled_source_do_not_launch(self):
        self.controller.observations['old']['idle']=False
        self.controller.tick(); self.now[0]+=20; self.controller.tick()
        self.assertEqual(self.host.launches,0)
        self.controller.observations['old']['head']='new input'
        self.controller.observations['old']['idle']=True
        self.controller.tick()
        self.assertEqual(self.host.launches,0)

    def test_uncertain_launch_is_never_retried_after_restart(self):
        self.controller.save(phase='launching',operation={'id':'reserved'})
        restarted=Controller(self.config,self.host,self.client,lambda:self.now[0])
        restarted.tick(); restarted.tick()
        self.assertEqual(restarted.state['phase'],'uncertain')
        self.assertEqual(self.host.launches,0)

    def test_invalid_receipt_or_forged_exclusions_cannot_bind(self):
        packet=self.launch(); self.receive(packet)
        self.host.valid=False
        with self.assertRaises(ValueError): self.controller.tick()
        self.host.valid=True
        atomic_json(packet/'RECEIVER.json',{'bootstrap_item_ids':['real-user-input']})
        with self.assertRaises(ValueError): self.controller.tick()
        self.assertEqual(json.loads(self.controller.binding_path.read_text())['active_thread'],'old')
        self.assertFalse((packet/'ACTIVE.json').exists())

    def test_late_source_steering_holds_cutover(self):
        packet=self.launch(); self.receive(packet)
        self.controller.observations['old']['head']='late user message'
        self.controller.tick()
        self.assertEqual(self.controller.state['phase'],'held')
        self.assertEqual(self.host.focused,[])

    def test_recovery_after_binding_commit_finishes_same_activation(self):
        packet=self.launch(); self.receive(packet)
        original=atomic_json
        def fail_marker(path,value):
            if Path(path).name=='ACTIVE.json': raise OSError('simulated power loss')
            original(path,value)
        with patch('team_runtime.rollover.atomic_json',side_effect=fail_marker):
            self.controller.step()
        self.assertEqual(self.controller.state['phase'],'activating')
        self.assertEqual(json.loads(self.controller.binding_path.read_text())['generation'],1)
        restarted=Controller(self.config,self.host,self.client,lambda:self.now[0])
        restarted.tick()
        self.assertEqual(json.loads(self.controller.binding_path.read_text())['generation'],1)
        self.assertEqual(len(json.loads(self.controller.binding_path.read_text())['entries']),2)
        self.assertEqual(self.host.launches,1)
        self.assertTrue((packet/'ACTIVE.json').exists())

    def test_activation_revalidates_after_restart_before_binding_commit(self):
        packet=self.launch(); self.receive(packet)
        operation=self.controller.state['operation']
        operation['successor']=self.controller.receiver(operation)
        self.controller.save(phase='activating',operation=operation)
        restarted=Controller(self.config,self.host,self.client,lambda:self.now[0])
        restarted.observations={**self.controller.observations,'old':{'head':'late turn','idle':True,'completed_turns':3}}
        restarted.step()
        self.assertEqual(restarted.state['phase'],'held')
        self.assertEqual(json.loads(self.controller.binding_path.read_text())['generation'],0)
        self.assertFalse((packet/'ACTIVE.json').exists())

    def test_activation_rejects_replaced_successor_after_restart(self):
        packet=self.launch(); self.receive(packet)
        operation=self.controller.state['operation']
        operation['successor']=self.controller.receiver(operation)
        self.controller.save(phase='activating',operation=operation)
        original=self.host.inspect_successor
        self.host.inspect_successor=lambda pane,expected_thread_id=None: ({'thread_id':'other','pane':pane}
            if pane=='%2' else original(pane,expected_thread_id))
        restarted=Controller(self.config,self.host,self.client,lambda:self.now[0])
        restarted.step()
        self.assertEqual(json.loads(self.controller.binding_path.read_text())['generation'],0)
        self.assertFalse((packet/'ACTIVE.json').exists())
        self.assertEqual(self.host.focused,[])

    def test_binding_capacity_holds_before_launch(self):
        self.binding['entries'] += [{'thread_id':f'old-{i}','pane':f'%{i+3}'} for i in range(99)]
        atomic_json(self.directory/'bindings.json',self.binding)
        self.controller.tick(); self.now[0]+=11; self.controller.tick()
        self.assertEqual(self.controller.state['phase'],'held')
        self.assertEqual(self.host.launches,0)
        self.assertEqual(len(json.loads(self.controller.binding_path.read_text())['entries']),100)

    def test_same_thread_in_a_replaced_native_process_cannot_activate(self):
        packet=self.launch(); self.receive(packet)
        operation=self.controller.state['operation']
        operation['successor']={**self.controller.receiver(operation),'agent_pid':10,'agent_start':1}
        self.controller.save(phase='activating',operation=operation)
        original=self.host.inspect_successor
        self.host.inspect_successor=lambda pane,expected_thread_id=None: (
            {'thread_id':'new','pane':pane,'agent_pid':11,'agent_start':2} if pane=='%2'
            else original(pane,expected_thread_id))
        self.controller.tick()
        self.assertEqual(self.controller.state['phase'],'held')
        self.assertFalse((packet/'ACTIVE.json').exists())

    def test_bootstrap_is_not_user_authority_and_same_turn_steering_survives(self):
        bootstrap=user('bootstrap','generated bootstrap')
        self.binding.update(generation=1,active_thread='new')
        self.binding['entries'].append({'thread_id':'new','pane':'%2','after_turn_id':'boot',
            'excluded_user_item_ids':['bootstrap'],'excluded_user_item_digests':{'bootstrap':digest(bootstrap['content'])}})
        atomic_json(self.directory/'bindings.json',self.binding)
        client=Native({'old':[turn('oldturn',user('old-user','old exact'))],
            'new':[turn('later',user('second','second exact')),turn('boot',bootstrap,user('steering',' exact steering\n'))]})
        source=NativeUserSource('native','work',{'thread_id':'old','project':'/project',
            'binding_path':str(self.directory/'bindings.json')},client)
        batch=source.poll(None)
        self.assertEqual([e.payload['text'] for e in batch.events],['old exact',' exact steering\n','second exact'])
        runtime=TeamRuntime(self.directory/'capture.sqlite3')
        self.addCleanup(runtime.close)
        runtime.accept_batch('work','native',None,batch.cursor,batch.events,_user_principal=source.principal)
        self.assertNotIn('generated bootstrap',[row['text'] for row in runtime.user_intents('work')])
        self.assertEqual(len(runtime.user_intents('work')),3)
        self.assertIsNone(source.poll(batch.cursor))
        client.turns['old'].insert(0,turn('old-late',user('old-late','late predecessor input')))
        later=source.poll(batch.cursor)
        self.assertIn('late predecessor input',[e.payload['text'] for e in later.events])
        self.assertNotIn('generated bootstrap',repr(later.events))
        client.turns['new'][1]['items'][0]['content'][0]['text']='changed generated bootstrap'
        with self.assertRaises(SourceCoverageError): source.poll(None)

    def test_cursor_identity_and_binding_generation_are_fenced(self):
        source=NativeUserSource('native','work',{'thread_id':'old','project':'/project'},Native({'old':[turn('t',user('u','exact'))]}))
        cursor=json.dumps({'thread_id':'other','anchor':'t'})
        with self.assertRaises(SourceCoverageError): source.poll(cursor)
        source.config['binding_path']=str(self.directory/'bindings.json')
        with self.assertRaises(SourceCoverageError): source.poll(json.dumps({'generation':2,'threads':{}}))


if __name__=='__main__': unittest.main()
