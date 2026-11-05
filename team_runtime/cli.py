from __future__ import annotations

import argparse
import json
import signal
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
    if set(config) - {'working_memory'} != required:
        raise ValueError(f'service config fields must be {sorted(required)}')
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
        from .native_provider import CodexProvider
        provider_factory = lambda timeout: CodexProvider(timeout=timeout, working_memory=config.get('working_memory'))
    runtime = TeamRuntime(config['db'])
    try:
        monitor = TeamMonitor(
            runtime,
            source_factory(config),
            provider_factory(config['provider_timeout']),
            scope=config['scope'],
            socket_path=config['socket'],
            poll_seconds=config['poll_seconds'],
            role_seconds=config['role_seconds'],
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
    arguments = parser.parse_args(argv)
    if arguments.command == 'demo':
        print(json.dumps(run_demo(arguments.db), indent=2, ensure_ascii=False))
    elif arguments.command == 'serve':
        run_service(arguments.config)
    elif arguments.command == 'rollover':
        from .rollover import run
        run(arguments.config)
    return 0
