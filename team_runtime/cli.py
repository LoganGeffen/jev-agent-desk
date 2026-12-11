from __future__ import annotations

import argparse
import json
import signal
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .conversation import ConversationTools
from .models import SourceEvent, UserPrincipal
from .monitor import TeamMonitor
from .runtime import TeamRuntime
from .scheduler import TeamScheduler
from .synthetic import SyntheticEffectTool, SyntheticReadTool, demo_provider


def load_service_config(path: Path) -> dict[str, Any]:
    try:
        config = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f'invalid service config: {type(error).__name__}') from error
    if not isinstance(config, dict):
        raise ValueError('service config must be an object')
    required = {
        'db', 'socket', 'scope', 'poll_seconds', 'role_seconds', 'provider_timeout', 'sources'
    }
    allowed = required | {'working_memory', 'supervision', 'assistant', 'analyst', 'connector_transport', 'analysis', 'brain'}
    if set(config) - allowed or required - set(config):
        raise ValueError(f'service config fields must include {sorted(required)}')
    if config.get('connector_transport', 'native') not in ('native', 'direct'):
        raise ValueError('connector_transport must be native or direct')
    if not isinstance(config['scope'], str) or not config['scope'].strip():
        raise ValueError('scope must be a non-empty string')
    for field in ('poll_seconds', 'role_seconds', 'provider_timeout'):
        value = config[field]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f'{field} must be positive')
    if not isinstance(config['sources'], list) or not config['sources']:
        raise ValueError('sources must be a non-empty list')
    for source in config['sources']:
        if not isinstance(source, dict) or not isinstance(source.get('kind'), str):
            raise ValueError('each source must be an object with a kind')
    for field in ('db', 'socket'):
        value = config[field]
        if not isinstance(value, str) or not value:
            raise ValueError(f'{field} must be a path string')
        resolved = Path(value)
        if not resolved.is_absolute():
            resolved = path.resolve().parent / resolved
        config[field] = str(resolved.resolve())
    if config['db'] == config['socket']:
        raise ValueError('db and socket paths must differ')
    analyst = config.get('analyst')
    def valid_engine(spec, nested=False):
        keys = {'engine', 'model', 'effort'} | (set() if nested else {'fallback'})
        return (isinstance(spec, dict) and not set(spec) - keys and spec.get('engine', 'codex') in {'codex', 'claude'}
                and all(isinstance(spec[key], str) and spec[key] for key in spec if key not in {'fallback', 'effort'})
                and ('effort' not in spec or (isinstance(spec['effort'], str) and spec['effort']) or
                     (isinstance(spec['effort'], dict) and spec['effort'] and set(spec['effort']) <= {'awareness', 'task_coordination'}
                      and all(isinstance(v, str) and v for v in spec['effort'].values())))
                and ('fallback' not in spec or valid_engine(spec['fallback'], True)))
    if analyst is not None and not valid_engine(analyst):
        raise ValueError('invalid analyst configuration')
    analysis = config.get('analysis')
    if analysis is not None:
        required_analysis = {'mode', 'interval_seconds', 'max_events', 'max_bytes'}
        if (not isinstance(analysis, dict) or required_analysis - set(analysis)
                or set(analysis) - (required_analysis | {'ledger', 'prompt_token_budget'})):
            raise ValueError('invalid analysis configuration')
        if analysis['mode'] != 'sweep':
            raise ValueError('analysis mode must be sweep')
        for field in ('interval_seconds', 'max_events', 'max_bytes'):
            value = analysis[field]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ValueError(f'analysis {field} must be positive')
        if type(analysis['max_events']) is not int or analysis['max_events'] > 64:
            raise ValueError('analysis max_events must be an integer no greater than 64')
        if type(analysis['max_bytes']) is not int:
            raise ValueError('analysis max_bytes must be an integer')
        if 'ledger' in analysis and type(analysis['ledger']) is not bool:
            raise ValueError('analysis ledger must be boolean')
        if 'prompt_token_budget' in analysis and (type(analysis['prompt_token_budget']) is not int
                or not 1000 <= analysis['prompt_token_budget'] <= 25000):
            raise ValueError('invalid analysis prompt token budget')
        if analysis.get('ledger'):
            if analyst and (analyst.get('engine', 'codex') != 'codex' or analyst.get('fallback')
                    or analyst.get('model', 'gpt-5.6-sol') != 'gpt-5.6-sol'):
                raise ValueError('ledger analysis requires Codex gpt-5.6-sol without fallback')
    brain = config.get('brain')
    if brain is not None:
        allowed_brain = {'path', 'aliases', 'session_roots', 'memory_root', 'voice_record', 'interval_seconds'}
        if not isinstance(brain, dict) or set(brain) - allowed_brain or 'path' not in brain:
            raise ValueError('invalid brain configuration')
        for field in ('path', 'aliases', 'memory_root', 'voice_record'):
            if field in brain:
                if not isinstance(brain[field], str) or not brain[field]:
                    raise ValueError('invalid brain path')
                item = Path(brain[field]).expanduser()
                brain[field] = str((item if item.is_absolute() else path.resolve().parent / item).resolve())
        roots = brain.get('session_roots', [])
        if not isinstance(roots, list) or any(not isinstance(item, str) or not item for item in roots):
            raise ValueError('invalid brain session roots')
        brain['session_roots'] = [str(Path(item).expanduser().resolve()) for item in roots]
        if ('interval_seconds' in brain and (isinstance(brain['interval_seconds'], bool)
                or not isinstance(brain['interval_seconds'], (int, float)) or brain['interval_seconds'] < 60)):
            raise ValueError('invalid brain interval')
    assistant = config.get('assistant')
    if assistant is not None:
        if not isinstance(assistant, dict) or set(assistant) - {'socket', 'principal_id', 'model', 'engine', 'worker_profiles', 'delegation', 'delegation_profiles', 'native', 'native_support_config', 'compact_brain_context', 'brain_path'}:
            raise ValueError('invalid assistant configuration')
        if assistant.get('engine', 'codex') not in {'codex', 'claude'}:
            raise ValueError('invalid assistant engine')
        for field in ('socket', 'principal_id'):
            if not isinstance(assistant.get(field), str) or not assistant[field].strip():
                raise ValueError(f'assistant {field} required')
        assistant_path = Path(assistant['socket'])
        if not assistant_path.is_absolute():
            assistant_path = path.resolve().parent / assistant_path
        assistant['socket'] = str(assistant_path.resolve())
        if assistant['socket'] in {config['db'], config['socket']}:
            raise ValueError('assistant socket must be distinct')
        if 'model' in assistant and (not isinstance(assistant['model'], str) or not assistant['model']):
            raise ValueError('assistant model must be a nonempty string')
        def resolve_setting(settings, key):
            value = settings.get(key)
            if not isinstance(value, str) or not value:
                raise ValueError(f'assistant {key} must be a path string')
            item = Path(value)
            settings[key] = str((item if item.is_absolute() else path.resolve().parent / item).resolve())
        for collection, fields, required_fields in (
            ('worker_profiles', {'cwd', 'executable', 'model', 'system_prompt', 'tools'}, {'cwd', 'executable', 'model', 'system_prompt'}),
            ('delegation_profiles', {'worktree', 'agent', 'model', 'effort', 'acceptance_criteria', 'review_required'},
             {'worktree', 'agent', 'acceptance_criteria'}),
        ):
            profiles = assistant.get(collection, {})
            if not isinstance(profiles, dict) or len(profiles) > 32:
                raise ValueError('invalid assistant profiles')
            for name, settings in profiles.items():
                if not isinstance(name, str) or not name or not isinstance(settings, dict) or set(settings) - fields or required_fields - set(settings):
                    raise ValueError('invalid assistant profile')
                for key in ('cwd', 'executable', 'worktree'):
                    if key in settings:
                        resolve_setting(settings, key)
                for key in ('model', 'system_prompt', 'agent', 'effort'):
                    if key in settings and (not isinstance(settings[key], str) or not settings[key]):
                        raise ValueError('invalid assistant profile text')
                for key in ('tools', 'acceptance_criteria'):
                    if key in settings and (not isinstance(settings[key], list) or any(not isinstance(v, str) or not v for v in settings[key])):
                        raise ValueError('invalid assistant profile list')
                if 'review_required' in settings and type(settings['review_required']) is not bool:
                    raise ValueError('review_required must be boolean')
        if 'native_support_config' in assistant:
            resolve_setting(assistant, 'native_support_config')
            if not assistant.get('native'):
                raise ValueError('Native support requires a native conversation binding')
        if 'compact_brain_context' in assistant and type(assistant['compact_brain_context']) is not bool:
            raise ValueError('compact_brain_context must be boolean')
        if 'brain_path' in assistant:
            resolve_setting(assistant, 'brain_path')
        native = assistant.get('native')
        if native is not None:
            if not isinstance(native, dict) or set(native) != {'thread_id', 'source_id', 'conversation_id'}:
                raise ValueError('invalid native conversation binding')
            if any(not isinstance(v, str) or not v for v in native.values()):
                raise ValueError('native binding values must be nonempty strings')
            sources = [s for s in config['sources'] if s.get('id') == native['source_id'] and s.get('kind') == 'native_user']
            if len(sources) != 1 or sources[0].get('thread_id') != native['thread_id']:
                raise ValueError('native conversation must match the configured original-user source')
        delegation = assistant.get('delegation')
        if delegation is not None:
            required_delegation = {'run_root', 'orchestration_root', 'agent_lead'}
            if not isinstance(delegation, dict) or required_delegation - set(delegation) or set(delegation) - (required_delegation | {'agent_lead_config', 'max_heavyweight'}):
                raise ValueError('invalid assistant delegation configuration')
            if str(uuid.UUID(delegation['orchestration_root'])) != delegation['orchestration_root'] or uuid.UUID(delegation['orchestration_root']).version != 4:
                raise ValueError('orchestration_root must be canonical UUIDv4')
            for key in ('run_root', 'agent_lead', 'agent_lead_config'):
                if key in delegation:
                    resolve_setting(delegation, key)
            cap = delegation.get('max_heavyweight', 2)
            if type(cap) is not int or not 1 <= cap <= 2:
                raise ValueError('max_heavyweight must be 1 or 2')
        elif assistant.get('delegation_profiles'):
            raise ValueError('delegation profiles require delegation configuration')
    supervision = config.get('supervision')
    if supervision is not None:
        if not isinstance(supervision, dict):
            raise ValueError('supervision must be an object')
        required_supervision = {
            'socket', 'run_root', 'agent_lead', 'command_cli', 'command_config',
            'poll_seconds', 'principal_id'
        }
        if set(supervision) - (required_supervision | {'agent_lead_config'}) or required_supervision - set(supervision):
            raise ValueError(f'supervision fields must include {sorted(required_supervision)}')
        if (isinstance(supervision['poll_seconds'], bool) or
                not isinstance(supervision['poll_seconds'], (int, float)) or
                supervision['poll_seconds'] <= 0):
            raise ValueError('supervision poll_seconds must be positive')
        if not isinstance(supervision['principal_id'], str) or not supervision['principal_id'].strip():
            raise ValueError('supervision principal_id must be non-empty')
        for field in ('socket', 'run_root', 'agent_lead', 'agent_lead_config',
                      'command_cli', 'command_config'):
            if field not in supervision:
                continue
            value = supervision[field]
            if not isinstance(value, str) or not value:
                raise ValueError(f'supervision {field} must be a path string')
            resolved = Path(value)
            if not resolved.is_absolute():
                resolved = path.resolve().parent / resolved
            supervision[field] = str(resolved.resolve())
        if supervision['socket'] in {config['db'], config['socket']}:
            raise ValueError('supervision socket must have a distinct path')
    return config


def run_service(
    config_path: Path,
    *,
    source_factory: Callable[[dict[str, Any]], Any] | None = None,
    provider_factory: Callable[[float], Any] | None = None,
) -> None:
    config = load_service_config(config_path)
    if source_factory is None:
        from .sources import sources_from_config
        source_factory = sources_from_config
    if provider_factory is None:
        from .native_provider import provider_from_config
        provider_factory = lambda timeout: provider_from_config(config.get('analyst'), timeout, config.get('working_memory'))
    runtime = TeamRuntime(config['db'], pull_forward=config.get('analysis', {}).get('mode') != 'sweep')
    try:
        supervisor = None
        if config.get('supervision'):
            from .supervision import BackgroundSupervisor
            supervisor = BackgroundSupervisor(runtime, config['supervision'], config['scope'])
        assistant = None
        if config.get('assistant'):
            from .assistant_host import AssistantHost
            assistant = AssistantHost(runtime,
                UserPrincipal(config['assistant']['principal_id'], True, frozenset({config['scope']})),
                {**config['assistant'], 'scope': config['scope']})
            if config['assistant'].get('native_support_config'):
                try:
                    assistant.configure_native_support()
                except Exception as error:
                    assistant.errors['native_support_start'] = type(error).__name__
        monitor = TeamMonitor(
            runtime,
            source_factory(config),
            provider_factory(config['provider_timeout']),
            scope=config['scope'],
            socket_path=config['socket'],
            poll_seconds=config['poll_seconds'],
            role_seconds=config['role_seconds'],
            supervisor=supervisor,
            assistant=assistant,
            analysis=config.get('analysis'),
            brain=config.get('brain'),
            self_emails=[source['account_email'] for source in config['sources'] if source.get('account_email')],
        )
        previous_handlers = {name: signal.getsignal(name) for name in (signal.SIGINT, signal.SIGTERM)}
        for name in previous_handlers:
            signal.signal(name, lambda _number, _frame: monitor.stop())
        try:
            monitor.run()
        finally:
            for name, handler in previous_handlers.items():
                signal.signal(name, handler)
    finally:
        runtime.close()


def run_demo(path: Path) -> dict:
    board: list[dict] = []
    read_tool = SyntheticReadTool(['Demo evidence is scoped to the demo project.'])
    effect_tool = SyntheticEffectTool(board)
    runtime = TeamRuntime(path, (read_tool, effect_tool))
    principal = UserPrincipal('demo-user', True, frozenset({'demo'}))
    run = uuid.uuid4().hex[:8]
    source_id = f'demo-source-{run}'
    runtime.accept_batch(
        'demo', source_id, None, '1',
        (SourceEvent(f'event-{run}', 'status', 1, {'text': 'Synthetic evidence'}, 'source:demo:1'),),
    )
    runtime.admit_correction(
        principal, 'demo', 'reporting_style', 'natural conversation', f'user:demo:{run}'
    )
    commitment = runtime.add_commitment(
        principal, 'demo', 'Review the pending synthetic evidence.', f'user:demo:{run}'
    )
    runtime.ensure_responsibility(f'awareness-{run}', 'demo', 'awareness', 60, 0)
    runtime.ensure_responsibility(f'coordination-{run}', 'demo', 'task_coordination', 60, 0)
    role_outcomes = TeamScheduler(runtime, demo_provider()).run_due(time.time())
    target = runtime.register_target(principal, f'board-{run}', 'demo', f'synthetic-board:{run}')
    task = runtime.create_task('demo', 'coordinator', 'Update the synthetic board', target['target_id'])
    task = runtime.claim_task(task['task_id'], f'demo-owner-{run}')
    runtime.set_grant(principal, 'demo', 'coordinator', read_tool.name, True)
    runtime.set_grant(principal, 'demo', 'coordinator', effect_tool.name, True)
    read_receipt = runtime.execute_tool(
        operation_id=f'read-{run}', task_id=task['task_id'], owner_id=task['owner_id'],
        owner_generation=task['owner_generation'], tool_name=read_tool.name,
        arguments={'query': 'demo'},
    )
    effect_receipt = runtime.execute_tool(
        operation_id=f'effect-{run}', task_id=task['task_id'], owner_id=task['owner_id'],
        owner_generation=task['owner_generation'], tool_name=effect_tool.name,
        arguments={'item': 'evidence reviewed'}, target_id=target['target_id'],
        target_generation=target['generation'],
    )
    conversation = ConversationTools(runtime)
    result = {
        'db': str(path),
        'decision': runtime.decisions('demo', 'reporting_style')[0],
        'open_commitment': commitment,
        'role_outcomes': role_outcomes,
        'read_status': read_receipt['status'],
        'effect_status': effect_receipt['status'],
        'synthetic_board': board,
        'conversation_tools': [schema['name'] for schema in conversation.schemas()],
        'context': conversation.call('team_context', {'scope': 'demo'}, principal),
    }
    runtime.close()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='python -m team_runtime')
    subparsers = parser.add_subparsers(dest='command', required=True)
    demo = subparsers.add_parser('demo', help='run the synthetic durable-team slice')
    demo.add_argument('--db', type=Path, required=True)
    serve = subparsers.add_parser('serve', help='run the continuous team monitor')
    serve.add_argument('--config', type=Path, required=True)
    rollover = subparsers.add_parser('rollover', help='run the host-owned interactive conversation continuity controller')
    rollover.add_argument('--config', type=Path, required=True)
    supervision = subparsers.add_parser('supervision', help='operate the private background-supervision inbox')
    supervision.add_argument('--socket', type=Path, required=True)
    supervision_actions = supervision.add_subparsers(dest='supervision_action', required=True)
    register = supervision_actions.add_parser('register')
    register.add_argument('--owner-run', required=True)
    register.add_argument('--reviewer-run', required=True)
    register.add_argument('--authority-ref', required=True)
    register.add_argument('--linked-task', required=True)
    revise = supervision_actions.add_parser('revise-review')
    revise.add_argument('--owner-run', required=True)
    revise.add_argument('--reviewer-run', required=True)
    revise.add_argument('--authority-ref', required=True)
    for name in ('status', 'inbox', 'claim'):
        supervision_actions.add_parser(name)
    settle = supervision_actions.add_parser('settle')
    settle.add_argument('--notice', required=True)
    settle.add_argument('--outcome', choices=['delivered', 'failed', 'uncertain'], required=True)
    loop_feedback = subparsers.add_parser('loops-feedback', help='record explicit user feedback on a ledger loop')
    loop_feedback.add_argument('--db', type=Path, required=True)
    loop_feedback.add_argument('--scope', required=True)
    loop_feedback.add_argument('--loop-id', required=True)
    loop_feedback.add_argument('--verdict', choices=['done', 'not_mine', 'ignore_like_this', 'wrong'], required=True)
    loop_feedback.add_argument('--note', default='')
    notice_feedback = subparsers.add_parser('notice-feedback', help='record explicit keep/toss notice feedback')
    notice_feedback.add_argument('--db', type=Path, required=True)
    notice_feedback.add_argument('--notice-id', required=True)
    notice_feedback.add_argument('--verdict', choices=['keep', 'toss'], required=True)
    arguments = parser.parse_args(argv)
    if arguments.command == 'demo':
        print(json.dumps(run_demo(arguments.db), indent=2, ensure_ascii=False))
    elif arguments.command == 'serve':
        run_service(arguments.config)
    elif arguments.command in ('loops-feedback', 'notice-feedback'):
        from . import loops
        db = sqlite3.connect(arguments.db, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute('BEGIN IMMEDIATE')
            loops.create_schema(db)
            if arguments.command == 'loops-feedback':
                result = loops.feedback(db, arguments.scope, arguments.loop_id, arguments.verdict, arguments.note)
            else:
                loops.record_notice_feedback(db, arguments.notice_id, arguments.verdict)
                result = {'notice_id': arguments.notice_id, 'verdict': arguments.verdict}
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
        print(json.dumps(result, ensure_ascii=False))
    elif arguments.command == 'rollover':
        from .rollover import run
        run(arguments.config)
    elif arguments.command == 'supervision':
        from .supervision import request
        action = arguments.supervision_action
        if action == 'register':
            payload = {
                'owner_run_id': arguments.owner_run,
                'reviewer_run_id': arguments.reviewer_run,
                'authority_ref': arguments.authority_ref,
            }
            payload['linked_task_id'] = arguments.linked_task
        elif action == 'revise-review':
            payload = {
                'owner_run_id': arguments.owner_run,
                'reviewer_run_id': arguments.reviewer_run,
                'authority_ref': arguments.authority_ref,
            }
        elif action == 'settle':
            payload = {'notice_id': arguments.notice, 'outcome': arguments.outcome}
        else:
            payload = {}
        print(json.dumps(request(arguments.socket, action, payload), indent=2, ensure_ascii=False))
    return 0
