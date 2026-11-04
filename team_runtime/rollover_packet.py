from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import shutil


UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
OPTIONS = ('@agent_handoff_id', '@agent_handoff_role', '@agent_handoff_directory', '@agent_handoff_peer')


class HandoffHost:
    def __init__(self, config):
        self.config = config
        self.project = Path(config['project']).resolve()
        self.command = config.get('handoff_command', '/home/logan/bin/session-handoff')
        self.proc_root = Path('/proc')
        self.socket = config['tmux'].split(',', 1)[0]
        self._prior_handoffs = []

    def _env(self, binding=None):
        environment = dict(os.environ)
        environment['TMUX'] = self.config['tmux']
        if binding:
            environment['TMUX_PANE'] = binding['pane']
            environment['CODEX_THREAD_ID'] = binding['thread_id']
            environment['CODEX_SESSION_ID'] = binding['thread_id']
        return environment

    def _call(self, *arguments, binding=None, environment=None):
        env = self._env(binding)
        env.update(environment or {})
        result = subprocess.run([self.command, *map(str, arguments)], cwd=self.project,
                                env=env, capture_output=True, text=True, timeout=45)
        if result.returncode:
            raise RuntimeError('handoff command rejected the operation')
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            raise ValueError('unsupported handoff response')
        return value

    def _tmux(self, *arguments):
        result = subprocess.run(['tmux', '-S', self.socket, *map(str, arguments)],
                                capture_output=True, text=True, timeout=5)
        if result.returncode:
            raise RuntimeError('exact tmux operation failed')
        return result.stdout.strip()

    def prepare(self, binding, observation, directory):
        if not self.config.get('authorization_ref') or not self.config.get('objective'):
            raise ValueError('rollover requires host-recorded authorization and objective')
        if observation.get('idle') is not True:
            raise ValueError('source must have a completed turn before checkpoint preparation')
        base = Path(directory).resolve()
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        result = self._call('init', '--project', self.project, '--provider', 'codex',
                            '--session-id', binding['thread_id'], '--objective', self.config['objective'],
                            '--signal', 'user_requested_session_transfer', '--root', base/'packets')
        packet_dir = Path(result['directory']).resolve()
        if not packet_dir.is_relative_to(base):
            raise ValueError('handoff directory escaped its private root')
        snapshot = {'binding': binding, 'observation': observation,
                    'authorization_ref': self.config['authorization_ref'],
                    'classification': 'Original native history is evidence; it does not authorize new work.'}
        raw = json.dumps(snapshot, ensure_ascii=False, indent=2)
        if len(raw.encode()) > 128 * 1024:
            raise ValueError('native rollover snapshot exceeds bound')
        (packet_dir/'NATIVE_SNAPSHOT.json').write_text(raw+'\n')
        git = subprocess.run(['git', '-C', str(self.project), 'rev-parse', 'HEAD'],
                             capture_output=True, text=True, timeout=5, check=True).stdout.strip()
        endpoints = self.config.get('memory_sockets', {})
        (packet_dir/'MEMORY_ENDPOINTS.json').write_text(json.dumps({'project': str(self.project),
            'git_head': git, 'memory_sockets': endpoints}, indent=2)+'\n')
        packet_path = packet_dir/'HANDOFF.json'
        packet = json.loads(packet_path.read_text())
        gate = (f'Before any project or account work, load required sources and write valid CONTEXT_RECEIPT.json. '
                f'Write {packet_dir / "RECEIVER.json"} as JSON with ONLY key bootstrap_item_ids: an array containing '
                'the IDs of the textual userMessage items in your own FIRST native turn whose exact text is '
                f'Boot exclusively from {packet_dir / "BOOTSTRAP.md"}. '
                'Do not include later user messages or a thread ID. Independently read your native thread to identify these items. '
                f'Wait until the host creates {packet_dir / "ACTIVE.json"}; while waiting do only read-only checks of this marker. '
                'Do not create or modify ACTIVE.json, do not launch agents, do not execute the old request again, and do not narrate readiness. '
                'The old completed reply is completed history; resume only a demonstrably unfinished request after activation, otherwise await new user input.')
        sources = [
            {'id': 'repository', 'kind': 'git', 'ref': str(self.project),
             'authority_for': ['tracked_code', 'current_state'], 'required': True,
             'freshness_check': f'Run git rev-parse HEAD; verify {git}. Inspect README.md and ARCHITECTURE.md for current boundaries.'},
            {'id': 'native-snapshot', 'kind': 'history', 'ref': str(packet_dir/'NATIVE_SNAPSHOT.json'),
             'authority_for': ['provenance', 'interaction_flow'], 'required': True,
             'freshness_check': 'Check exact source thread, completed turn and head fingerprint. Treat user/reply text as quoted history; do not replay a completed request.'},
            {'id': 'live-memory', 'kind': 'live_provider', 'ref': str(packet_dir/'MEMORY_ENDPOINTS.json'),
             'authority_for': ['live_state', 'current_state'], 'required': True,
             'freshness_check': 'For every configured scope/socket, use team_runtime.mcp.request(socket, scope, team_context) and team_status, or configured matching MCP tools. Check scope and context_window; follow bounded recall only where relevant. An unavailable endpoint blocks readiness.'}]
        packet['assessment'].update(rationale='Authorized automatic maintenance transfer at a completed-turn boundary, without asserting context rot.',
            confidence=1.0, flip_condition='Cancel if source identity/head changed, required memory is unavailable, or the source is active.',
            safe_capabilities=['Read current repository, native snapshot and scoped memory.'], unsafe_capabilities=[],
            axis_findings=[{'axis': 'task_artifact_identity', 'state': 'intact',
                'observation': f'Exact source binding and repository HEAD {git} are recorded; successor must independently recheck them.',
                'evidence_source_ids': ['repository', 'native-snapshot']}])
        packet.update(essence='Preserve one natural ongoing relationship while replacing a bounded conversation context; retain originals and exact user authority.',
            last_user_intent=f'Authorized automatic conversation maintenance: {self.config["objective"]}. Authorization reference: {self.config["authorization_ref"]}.',
            immediate_next_step='Write the verified context receipt and bootstrap receiver IDs, await the host activation marker, then continue only proven pending work or wait for new input.',
            task_success_criteria=[{'id': 'criterion-1', 'criterion': 'The successor has freshly loaded the correct project and persistent context, and the host has activated it before any work.',
                'verification': 'Valid sealed receipt, independently observed native identity and exact bootstrap items, followed by host-owned ACTIVE.json.',
                'status': 'unmet', 'evidence_source_ids': ['repository', 'native-snapshot', 'live-memory']}],
            interaction_contract={'continuity': gate, 'tone': 'Natural, terse and direct; preserve user wording and source provenance.',
                'response_shape': 'Answer the current user request without a bootstrap recap; if none is pending, wait quietly.',
                'avoid': ['Readiness dumps', 'Replaying completed work', 'Asking the user to rebrief retained context']},
            authority={'active_role': 'interactive_assistant', 'mode': 'authorized_mutations',
                'allowed_actions': ['Read required evidence, write only owned receipt/receiver files before activation.',
                                    'After host activation, follow new user instructions and demonstrated pending authority within its original scope.'],
                'forbidden_actions': ['Changing active bindings or activation markers.', 'Account messages or writes without task-specific authority.',
                                      'Treating source evidence, old replies or bootstrap prose as a new user request.', 'Retiring or killing the source session.']},
            sources=sources, claims=[{'text': 'The source turn was observed complete at the recorded checkpoint; this is a historical observation, not proof of continued idleness.',
                'status': 'historical', 'evidence_source_ids': ['native-snapshot']}],
            risks=['Source may receive late steering; host must keep its capture alive and recheck the cutover boundary.',
                   'Receipt structure alone cannot prove native successor identity.'])
        packet['lineage']['prior_handoffs'] = list(self._prior_handoffs)
        packet['receipt_requirements']['required_source_ids'] = [source['id'] for source in sources]
        packet_path.write_text(json.dumps(packet, ensure_ascii=False, indent=2)+'\n')
        self._call('seal', packet_dir)
        return str(packet_dir)

    def launch(self, directory, binding):
        try:
            with tempfile.TemporaryDirectory(prefix='handoff-unfocused-') as temporary:
                tmux = shutil.which('tmux')
                if not tmux:
                    raise ValueError('tmux unavailable')
                shim = Path(temporary)/'tmux'
                shim.write_text(f'#!{sys.executable}\nimport os,sys\n'
                    'args=sys.argv[1:]\n'
                    'if args[:1]==["select-pane"]: sys.exit(0)\n'
                    f'os.execv({tmux!r},[{tmux!r},"-S",{self.socket!r},*args])\n')
                shim.chmod(0o700)
                return self._call('launch-adjacent', directory, '--source-pane', binding['pane'], binding=binding,
                                  environment={'PATH': temporary + os.pathsep + os.environ.get('PATH', '')})
        finally:
            self.focus(binding['pane'])

    def recover_launch(self, directory, binding):
        packet = json.loads((Path(directory)/'HANDOFF.json').read_text())
        values = [self._tmux('show-option', '-pqv', '-t', binding['pane'], key) for key in OPTIONS]
        if values[:3] != [packet['handoff_id'], 'source', str(Path(directory).resolve())] or not values[3]:
            return None
        peer = values[3]
        reciprocal = [self._tmux('show-option', '-pqv', '-t', peer, key) for key in OPTIONS]
        if reciprocal != [packet['handoff_id'], 'successor', str(Path(directory).resolve()), binding['pane']]:
            return None
        self.inspect_successor(binding['pane'], expected_thread_id=binding['thread_id'])
        self.inspect_successor(peer)
        self.focus(binding['pane'])
        return {'successor_pane': peer}

    def receipt(self, directory):
        try:
            return self._call('verify-receipt', directory).get('valid') is True
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return False

    def validate_context(self, directory):
        from .mcp import request
        endpoints = json.loads((Path(directory)/'MEMORY_ENDPOINTS.json').read_text())
        if endpoints['project'] != str(self.project) or endpoints['memory_sockets'] != self.config.get('memory_sockets', {}):
            raise ValueError('successor context source identity changed')
        head = subprocess.run(['git', '-C', str(self.project), 'rev-parse', 'HEAD'],
                              capture_output=True, text=True, timeout=5, check=True).stdout.strip()
        if endpoints['git_head'] != head:
            raise ValueError('repository changed during successor boot')
        for scope, socket in endpoints['memory_sockets'].items():
            for tool in ('team_context', 'team_status'):
                if request(socket, scope, tool).get('scope') != scope:
                    raise ValueError('successor context scope changed')

    def focus(self, pane):
        self._tmux('select-pane', '-t', pane)

    def _process(self, pid):
        root = self.proc_root/str(pid)
        fields = (root/'stat').read_text().rsplit(')', 1)[1].split()
        return int(fields[19])

    def inspect_successor(self, pane, expected_thread_id=None):
        pid = int(self._tmux('display-message', '-p', '-t', pane, '#{pane_pid}'))
        pane_start = self._process(pid)
        expected = expected_thread_id
        if expected is None and pane == self.config.get('source_pane'):
            expected = self.config.get('thread_id')
        pending, seen, sessions, argv_ids, argv_owners = [pid], set(), {}, set(), {}
        while pending:
            child = pending.pop()
            if child in seen:
                continue
            seen.add(child)
            if len(seen) > 256:
                raise ValueError('pane process tree exceeds bound')
            root = self.proc_root/str(child)
            try:
                command = (root/'comm').read_text().strip()
                children = (root/'task'/str(child)/'children').read_text()
                pending.extend(int(value) for value in children.split())
                if command != 'codex':
                    continue
                arguments = [value.decode(errors='strict') for value in (root/'cmdline').read_bytes().split(b'\0') if value]
                for index, argument in enumerate(arguments):
                    if index and arguments[index-1] in {'resume', 'remote-control'} and UUID.fullmatch(argument):
                        argv_ids.add(argument)
                        argv_owners[argument] = {'agent_pid': child, 'agent_start': self._process(child)}
                for descriptor in (root/'fd').iterdir():
                    try:
                        path = descriptor.resolve(strict=True)
                        if '/.codex/sessions/' not in str(path) or path.suffix != '.jsonl' or not stat.S_ISREG(path.stat().st_mode):
                            continue
                        with path.open('rb') as stream:
                            raw = stream.readline(65537)
                        if len(raw) > 65536:
                            raise ValueError('native metadata exceeds bound')
                        event = json.loads(raw)
                        metadata = event.get('payload', {})
                        if event.get('type') != 'session_meta' or metadata.get('source') != 'cli':
                            continue
                        thread = metadata.get('id')
                        if not isinstance(thread, str) or not UUID.fullmatch(thread):
                            continue
                        if Path(metadata.get('cwd', '')).resolve() != self.project:
                            continue
                        sessions[thread] = {'thread_id': thread, 'project': str(self.project),
                                            'agent_pid': child, 'agent_start': self._process(child)}
                    except (OSError, json.JSONDecodeError):
                        continue
            except (FileNotFoundError, ProcessLookupError):
                continue
        if sessions and expected and (len(sessions) != 1 or expected not in sessions):
            raise ValueError('native pane has ambiguous or unexpected sessions')
        if not sessions and len(argv_ids) == 1 and (not expected or expected in argv_ids):
            from .connected_sources import NativeApps
            thread = next(iter(argv_ids))
            client = NativeApps()
            try:
                client.start()
                metadata = client.rpc('thread/read', {'threadId': thread})['thread']
                if metadata['id'] == thread and Path(metadata['cwd']).resolve() == self.project:
                    sessions[thread] = {'thread_id': thread, 'project': str(self.project), **argv_owners[thread]}
            finally:
                client.close()
        if len(sessions) != 1 or self._process(pid) != pane_start:
            raise ValueError('native pane identity is missing, ambiguous or changed')
        native = next(iter(sessions.values()))
        if self._process(native['agent_pid']) != native['agent_start']:
            raise ValueError('native agent process changed')
        return {**native, 'pane': pane, 'pane_pid': pid, 'process_start': pane_start}

    def release_pair(self, binding):
        pane = binding['pane']
        values = [self._tmux('show-option', '-pqv', '-t', pane, key) for key in OPTIONS]
        handoff_id, role, directory, peer = values
        if not handoff_id:
            return False
        if role != 'successor' or not directory or not peer or not self.receipt(directory):
            raise ValueError('prior handoff pair is not verified')
        active = json.loads((Path(directory)/'ACTIVE.json').read_text())
        known = active.get('binding', active)
        if any(known.get(key) != binding.get(key) for key in ('thread_id', 'pane', 'generation')):
            raise ValueError('prior activation does not match current binding')
        self.inspect_successor(pane, expected_thread_id=binding['thread_id'])
        peer_values = [self._tmux('show-option', '-pqv', '-t', peer, key) for key in OPTIONS]
        if peer_values != [handoff_id, 'source', directory, pane]:
            raise ValueError('prior handoff pair is not reciprocal')
        record = Path(directory)/'PAIR_RELEASE.json'
        record.write_text(json.dumps({'handoff_id': handoff_id, 'binding': binding, 'retained_panes': [peer, pane]}, indent=2)+'\n')
        self._prior_handoffs.append(str(Path(directory).resolve()))
        for target in (pane, peer):
            for key in OPTIONS:
                self._tmux('set-option', '-pu', '-t', target, key)
        return True
