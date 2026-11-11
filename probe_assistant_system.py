import argparse
from dataclasses import fields
import json
import os
from pathlib import Path
import tempfile
import threading
import subprocess
import sys
import time

from team_runtime import TeamRuntime, UserPrincipal
from team_runtime.assistant_host import AssistantHost, request
from team_runtime.assistant_provider import NativeConversationProvider
from team_runtime.assistant_workers import StreamWorkerGateway
from team_runtime.monitor import TeamMonitor
from team_runtime.sources import snapshot_batch, SourceCoverageError
from team_runtime.synthetic import demo_provider


class FileEvidence:
    source_id = 'fictional-schedule'
    scope = 'afternoon'

    def __init__(self, path):
        self.path = path

    def poll(self, cursor):
        if not self.path.exists():
            raise SourceCoverageError('Fictional calendar source unavailable')
        return snapshot_batch(self.source_id, self.scope, cursor,
                              json.loads(self.path.read_text()), 'fixture:calendar')


class CapturedProvider(NativeConversationProvider):
    def __init__(self, root, **kwargs):
        super().__init__(**kwargs)
        self.root, self.calls = root, 0
        self.capture_lock = threading.Lock()

    def respond(self, turn):
        with self.capture_lock:
            self.calls += 1
            stem = self.root / f'model-{self.calls}'
        data = {field.name: getattr(turn, field.name) for field in fields(turn) if field.name != 'read'}
        stem.with_suffix('.input.json').write_text(json.dumps(data, indent=2))
        result = super().respond(turn)
        stem.with_suffix('.output.json').write_text(json.dumps({'result': result, 'identity': self.last_run, 'reads': self.last_reads}, indent=2))
        return result


def run(root, model, worker_model):
    root.mkdir(parents=True, exist_ok=False)
    os.chmod(root, 0o700)
    evidence = root / 'schedule.json'
    evidence.write_text(json.dumps({'text': 'Internal validation review intended tomorrow morning. No calendar booking confirmed. Chart draft expected later.'}))
    runtime = TeamRuntime(root / 'assistant.sqlite')
    gateway = StreamWorkerGateway(runtime)
    binding = None
    results = {'evidence_class': 'real models and native worker; fictional source/work, synthetic background analyst',
               'steps': [], 'checks': {}, 'voice': 'No microphone or physical device exercised'}
    with tempfile.TemporaryDirectory(prefix='assistant-afternoon-') as sockets:
        host = None
        try:
            provider = CapturedProvider(root, model=model, timeout=120)
            host = AssistantHost(runtime, UserPrincipal('fixture-user', True, frozenset({'afternoon'})),
                {'scope': 'afternoon', 'socket': str(Path(sockets) / 'assistant.sock')},
                provider=provider, gateway=gateway)
            provider.awareness = host.awareness
            monitor = TeamMonitor(runtime, [FileEvidence(evidence)], demo_provider(), scope='afternoon',
                                  socket_path=Path(sockets) / 'monitor.sock', poll_seconds=1, role_seconds=60)
            monitor._poll_sources()
            monitor.scheduler.close()
            results['background_roles'] = 'Existing scheduler separately tested; this run uses real backing reconciliation in the host attention role.'
            host.start()
            stop = threading.Event()
            def background():
                while not stop.wait(.25):
                    monitor._poll_sources()
                    host.tick()
            thread = threading.Thread(target=background, daemon=True)
            thread.start()
            def drain(timeout=120):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    time.sleep(.3)
                    if not host.pending:
                        return
                raise TimeoutError('automatic reconciliation did not settle')
            path = host.control.path
            conversation = request(path, 'open', {'conversation_id': 'ordinary-afternoon'})
            cid = conversation['conversation_id']
            def call(action, **arguments):
                value = request(path, action, {'conversation_id': cid, **arguments})
                results['steps'].append({'action': action, 'arguments': arguments, 'result': value})
                (root / 'results.json').write_text(json.dumps(results, indent=2, default=str))
                return value
            first = call('user_text', text='Cedar validation is my priority. Aim for tomorrow morning’s internal review, with synthetic data only. Moss cost work can wait. Remind me to review the chart when it is ready.', request_id='priorities')
            results['checks']['initial_answer'] = first.get('deliverable') is True
            results['checks']['commitment_recorded'] = bool(runtime.commitments('afternoon'))
            evidence.write_text(json.dumps({'text': 'Supplier update: validation data delayed until tomorrow afternoon. Existing morning review is now at risk. Still no confirmed calendar booking.'}))
            monitor._poll_sources()
            time.sleep(.5)
            drain()
            results['automatic_source_events'] = host.service.events(cid, limit=200)
            call('user_text', text='Then make the intended internal review after three. I still owe the separate chart review; do not call anything booked.', request_id='correction')
            binding = gateway.launch('private-worker', root, executable='/home/logan/bin/claude-wsl', model=worker_model,
                system_prompt='You are a disposable fictional ML worker. Only you know samples 17–24 were excluded after a calibration anomaly. The chart draft is ready. If asked to rerun, use Bash only to run exactly sleep 8; then report the fictional rerun completed and score dropped three points. No other tools, files, network or real work. Other replies concise. Keep your ongoing session context.', tools=('Bash',))
            host.control.workers['ml'] = binding
            host.workers['ml'] = binding
            call('user_text', text='Ask the ml worker what it found that could explain the odd chart.', request_id='worker-question')
            def await_results(count, timeout=90):
                end = time.monotonic() + timeout
                while time.monotonic() < end:
                    rows = [row for row in host.service.events(cid, limit=200) if row['kind'] == 'worker_result']
                    if len(rows) >= count:
                        return rows
                    time.sleep(.2)
                raise TimeoutError('worker result not observed')
            worker_results = await_results(1)
            results['checks']['worker_private_fact'] = '17' in worker_results[0]['text'] and '24' in worker_results[0]['text']
            call('user_text', text='Keep those samples excluded and rerun. Flag it if the score drops more than two points. Leave the job going while I return to priorities.', request_id='worker-rerun')
            end = time.monotonic() + 30
            while time.monotonic() < end:
                events = gateway.poll(binding)['events']
                if any(event['payload'].get('tools') for event in events):
                    break
                time.sleep(.1)
            results['worker_during_return'] = gateway.inspect(binding)
            call('return_home', request_id='return-home')
            returned = call('user_text', text='Back with you. What changed, and what do I still owe?', request_id='informed-return')
            results['checks']['same_worker_after_return'] = gateway.inspect(binding)['binding'] == binding
            worker_results = await_results(2)
            results['worker_results'] = worker_results
            drain()
            results['automatic_attention'] = host.awareness.attention_view()
            results['automatic_result_events'] = host.service.events(cid, limit=200)
            last = worker_results[-1]
            call('acknowledge', event_id=last['event_id'], request_id='ack-result')
            call('user_text', text='I have seen the score drop. Please do not repeat that alert. I still have not reviewed the chart.', request_id='ack-and-commitment')
            evidence.write_text(json.dumps({'text': 'Unrelated Moss team changed its chart color to green. No schedule or Cedar change.'}))
            monitor._poll_sources()
            time.sleep(.5)
            drain()
            results['after_irrelevant_update'] = host.service.events(cid, limit=200)
            evidence.unlink()
            monitor._poll_sources()
            time.sleep(.5)
            drain()
            call('user_text', text='I am back on my phone. Give me the short version: what do I owe and what is actually confirmed?', request_id='phone-return')
            results['checks']['unavailable_source_visible'] = any(x['data_state'] == 'unavailable' for x in host.awareness.source_coverage())
            results['checks']['commitment_retained'] = bool(runtime.commitments('afternoon'))
            results['checks']['worker_identity_observed'] = gateway.inspect(binding)['model'] is not None
            results['worker_identity'] = gateway.inspect(binding)
            results['context'] = host.service.context_for(cid, host.control.principal)
            results['status'] = 'completed_for_independent_review'
        except Exception as error:
            results['status'] = 'failed'
            results['error'] = type(error).__name__ + ': ' + str(error)
        finally:
            if 'stop' in locals():
                stop.set()
                thread.join(timeout=5)
            if host:
                host.stop()
            if binding:
                try:
                    gateway.close(binding)
                except Exception as error:
                    results['cleanup_error'] = type(error).__name__
            runtime.close()
            (root / 'results.json').write_text(json.dumps(results, indent=2, default=str))
    if results['status'] == 'completed_for_independent_review':
        resumed = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--resume', '--output', str(root), '--model', model],
                                 timeout=150, capture_output=True, text=True)
        results['restart_process_exit'] = resumed.returncode
        if (root / 'restart.json').exists():
            results['restart'] = json.loads((root / 'restart.json').read_text())
        else:
            results['restart_error'] = resumed.stderr[-1000:]
        (root / 'results.json').write_text(json.dumps(results, indent=2, default=str))
    print(json.dumps({'status': results['status'], 'checks': results['checks'], 'error': results.get('error')}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Opt-in real-model integrated assistant probe using fictional work only')
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--model', default='gpt-6.1-sol')
    parser.add_argument('--worker-model', default='haiku')
    args = parser.parse_args()
    if args.resume:
        from team_runtime.assistant import AssistantService
        root = args.output.resolve()
        runtime = TeamRuntime(root / 'assistant.sqlite')
        provider = CapturedProvider(root, model=args.model)
        provider.calls = 1000
        service = AssistantService(runtime, provider, gateway=StreamWorkerGateway(runtime), recent_limit=2)
        principal = UserPrincipal('fixture-user', True, frozenset({'afternoon'}))
        cid = 'ordinary-afternoon'
        try:
            service.poll_workers(cid)
            result = service.user_text(principal, cid,
                'After reconnecting, what is the current intended review time, what remains on me, and what worker result is actually known? Do not repeat an acknowledged alert.', 'restart-return')
            (root / 'restart.json').write_text(json.dumps({'result': result, 'context': service.context_for(cid, principal),
                'identity': provider.last_run, 'reads': provider.last_reads, 'pid': os.getpid(),
                'evidence_class': 'new OS process, same database, recent conversation limited to two events; owned stream worker already closed'}, indent=2))
        finally:
            runtime.close()
    else:
        run(args.output.resolve(), args.model, args.worker_model)
