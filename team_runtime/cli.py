from __future__ import annotations

import argparse
import json
from pathlib import Path
import time
import uuid

from .conversation import ConversationTools
from .models import SourceEvent, UserPrincipal
from .runtime import TeamRuntime
from .scheduler import TeamScheduler
from .synthetic import SyntheticEffectTool, SyntheticReadTool, demo_provider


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
    arguments = parser.parse_args(argv)
    if arguments.command == 'demo':
        print(json.dumps(run_demo(arguments.db), indent=2, ensure_ascii=False))
    return 0
