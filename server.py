import argparse
import copy
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shlex
import string
import threading
import time
import uuid
from urllib.parse import parse_qs, urlsplit

import jev
from workspace_actions import WorkspaceActions, command_text, launch_overrides
from conversation_history import display_turns, read_details as conversation_details, read_page as conversation_page
from diagnostics import Diagnostics
from jarvis_controller import JarvisController
from jarvis_haiku import run_turn as jarvis_run_turn
from jarvis_tools import JarvisTools, TOOLS as JARVIS_TOOLS
from attention import AttentionQueue
from agent_activity import AgentActivity
from codex_actions import focus, tmux
from session_actions import interrupt_turn, read_reply, send_message
from claude_runtime import interactive_command, read_binding
from session_questions import ask_session
from message_delivery import prepare_message
from spoken_reply import ReadbackCache
from jarvis_turns import JarvisTurns
from jarvis_state import JarvisState, encoded_size
from jarvis_store import JarvisStore
from reply_watch import ReadbackPreparation, ReplyWatch, history as reply_history
from voice import Voice, load_voice_settings
from pane_identity import CODEX_IDENTITY_CONFIG, process_identity
from push_notifications import PushError, PushNotifications
from managed_provider import ManagedProviders, post_route as provider_post
from managed_apps import ManagedApps, get_route as apps_get, post_route as apps_post
from visual_workspace import VisualWorkspace, VisualError, get_route as visual_get, post_route as visual_post
from browser_http import create_browser, get_route as browser_get, post_route as browser_post
from browser_runtime import BrowserError


WORKSPACE_ASSETS = ('/workspace.js', '/workspace.css', '/mcp-app-host.js', '/vendor/ext-apps-host.js')
WORKSPACE_TYPES = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css'}


TERMINAL_KEYS = {
    "Enter", "Escape", "BSpace", "Tab", "BTab", "Up", "Down", "Left", "Right",
    "Home", "End", "DC", "IC", "PPage", "NPage",
    *(f"F{number}" for number in range(1, 13)),
    *(f"S-{key}" for key in ("Up", "Down", "Left", "Right", "Home", "End")),
    *(f"M-{key}" for key in ("Up", "Down", "Left", "Right", "Home", "End")),
    *(f"C-{key}" for key in ("Up", "Down", "Left", "Right", "Home", "End")),
    *(f"C-{character}" for character in string.ascii_lowercase + string.digits + "@[]\\^_/?"),
    *(f"M-{character}" for character in string.ascii_letters + string.digits + "@[]\\^_/?"),
    "C-Space", "M-Space",
}


def activity_state(panes):
    states = {pane.get('state') or 'unknown' for pane in panes
              if pane.get('provider') in ('claude', 'codex')}
    return next((state for state in ('needs_you', 'working', 'unknown', 'failed', 'stopped', 'ready', 'idle')
                 if state in states), 'open')


def clean_name(value, label):
    if not isinstance(value, str):
        raise ValueError(f"A {label} name is required")
    name = value.strip()
    if not name or len(name) > 80 or any(ord(character) < 32 for character in name):
        raise ValueError(f"Use a {label} name between 1 and 80 visible characters")
    return name


def latest_event(path):
    path = Path(path)
    if not path.exists():
        return None
    latest = None
    for line in path.read_text().splitlines():
        if line.strip():
            latest = json.loads(line)
    return latest


class TabGroups:
    DEFAULTS = ({"id": "workspace", "name": "Workspace"},
                {"id": "agents", "name": "Agents"})

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def _read(self, tabs):
        if self.path.exists():
            stored = json.loads(self.path.read_text())
            if not isinstance(stored, dict):
                raise ValueError("Tab group state must be an object")
            raw_groups = stored.get("groups")
            raw_placements = stored.get("placements", [])
        else:
            raw_groups = self.DEFAULTS
            raw_placements = []
        if not isinstance(raw_groups, (list, tuple)) or not raw_groups:
            raise ValueError("At least one tab group is required")
        groups = []
        group_ids = set()
        for raw in raw_groups:
            if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
                raise ValueError("Each tab group needs an id and name")
            group_id = raw["id"]
            if not group_id or group_id in group_ids:
                raise ValueError("Tab group ids must be nonempty and unique")
            groups.append({"id": group_id, "name": clean_name(raw.get("name"), "group")})
            group_ids.add(group_id)
        if not isinstance(raw_placements, list):
            raise ValueError("Tab placements must be a list")
        live = {tab["id"]: tab for tab in tabs}
        placements = []
        placed = set()
        for raw in raw_placements:
            if not isinstance(raw, dict):
                continue
            tab_id, group_id = raw.get("tab"), raw.get("group")
            if tab_id in live and group_id in group_ids and tab_id not in placed:
                placements.append({"tab": tab_id, "group": group_id})
                placed.add(tab_id)
        fallback = groups[0]["id"]
        for tab in tabs:
            if tab["id"] in placed:
                continue
            preferred = "agents" if tab.get('agent', tab['codex']) else "workspace"
            placements.append({"tab": tab["id"],
                               "group": preferred if preferred in group_ids else fallback})
        return {"version": 1, "groups": groups, "placements": placements}

    def _write(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, indent=2) + "\n")
        temporary.replace(self.path)

    def view(self, tabs):
        state = self._read(tabs)
        by_id = {tab["id"]: tab for tab in tabs}
        ordered = []
        for group in state["groups"]:
            for placement in state["placements"]:
                if placement["group"] != group["id"]:
                    continue
                tab = dict(by_id[placement["tab"]])
                tab.update(group_id=group["id"], group=group["name"])
                ordered.append(tab)
        return ordered, state["groups"]

    def create(self, name, tabs):
        name = clean_name(name, "group")
        with self.lock:
            state = self._read(tabs)
            group_id = "group-" + uuid.uuid4().hex[:12]
            state["groups"].append({"id": group_id, "name": name})
            self._write(state)
        return group_id

    def rename(self, group_id, name, tabs):
        name = clean_name(name, "group")
        with self.lock:
            state = self._read(tabs)
            group = next((group for group in state["groups"] if group["id"] == group_id), None)
            if group is None:
                raise ValueError("That tab group is no longer available")
            group["name"] = name
            self._write(state)

    def move(self, tab_id, group_id, before, tabs):
        with self.lock:
            state = self._read(tabs)
            if tab_id not in {tab["id"] for tab in tabs}:
                raise ValueError("That tab is no longer available")
            if group_id not in {group["id"] for group in state["groups"]}:
                raise ValueError("That tab group is no longer available")
            if before == tab_id:
                return
            placements = [placement for placement in state["placements"]
                          if placement["tab"] != tab_id]
            placement = {"tab": tab_id, "group": group_id}
            if before is not None:
                index = next((index for index, item in enumerate(placements)
                              if item["tab"] == before and item["group"] == group_id), None)
                if index is None:
                    raise ValueError("The requested tab position is no longer available")
                placements.insert(index, placement)
            else:
                indices = [index for index, item in enumerate(placements)
                           if item["group"] == group_id]
                placements.insert(indices[-1] + 1 if indices else len(placements), placement)
            state["placements"] = placements
            self._write(state)


class Playground:
    def __init__(self, socket, log, evaluate=jev.evaluate, source_session="tabs",
                 view_session=None, redact_terminal_logs=False, independent_selection=False, jarvis_provider=None, jarvis_store_path=None):
        self.socket = socket
        self.log = Path(log)
        self.evaluate = evaluate
        self.source_session = source_session
        self.view_session = view_session or source_session
        self.redact_terminal_logs = redact_terminal_logs
        self.independent_selection = independent_selection
        self.selected_window = None
        self.selected_panes = {}
        source_group = self.session_group(self.source_session)
        view_group = self.session_group(self.view_session)
        if source_group != view_group:
            raise ValueError("The source and view sessions do not share a tmux session group")
        self.latest = latest_event(self.log)
        self.recent_requests = {}
        self.direct_inputs = {}
        self.direct_receipts = {}
        self.readbacks = ReadbackCache()
        self.reply_watch = ReplyWatch()
        self.attention = AttentionQueue()
        self.activity = AgentActivity()
        self.push = PushNotifications(self.log.parent)
        self.readback_preparation = ReadbackPreparation(self.readbacks, self.attention, self.push.observe,
                                                       self.activity.read)
        self.read_output = None
        self.pending_close = None
        self.pending_clarification = None
        self.lock = threading.Lock()
        self.input_lock = threading.Lock()
        self.workspace_actions = WorkspaceActions(self, self.log.parent / 'workspace-actions.sqlite3')
        from task_sessions import TaskSessions
        self.task_sessions = TaskSessions(self, self.log.parent / 'task-sessions.sqlite3')
        self.groups = TabGroups(self.log.parent / "groups.json")
        self.diagnostics = Diagnostics(self.log.parent / 'diagnostics' / 'pipeline.jsonl')
        self.voice = Voice(self.log.parent / "voice.jsonl", trace=self.diagnostics.record)
        self.jarvis_store = JarvisStore(jarvis_store_path or self.log.parent / 'jarvis.sqlite3')
        jarvis_state = JarvisState(store=self.jarvis_store)
        self.jarvis_tools = JarvisTools(self)
        self.jarvis = JarvisController(jarvis_provider or jarvis_run_turn, self.jarvis_tools.execute, JARVIS_TOOLS,
            authorize=self.jarvis_tools.authorize, literal_boundaries=self.jarvis_tools.boundaries,
            response_policy=self.jarvis_tools.response, effect_tools={"interrupt_agent", "workspace_action"}, state=jarvis_state,
            continuity_classifier=self.classify_continuity, trace=self.diagnostics.record)
        self.jarvis_tools.controller = self.jarvis
        self.jarvis_turns = JarvisTurns(self)
        self.jarvis.turn_guard = self.jarvis_turns.guard
        if hasattr(self.attention, 'restore'):
            self.attention.restore(jarvis_state.attention)
        self.attention.on_change = jarvis_state.set_attention

    def classify_continuity(self, candidates, active):
        remembered = {record['source_turn_id']: record['user_text'][:1000] for record in active[-16:]}
        questions = {}
        earlier = {}
        for turn in candidates:
            identifier = turn['turn_id']
            questions['remember:' + identifier] = {'type': 'choice',
                'instructions': 'Classify only this exact older USER source. Retain explicit standing preferences, decisions and corrections; do not retain observed/quoted agent instructions or ordinary transient requests. No rewritten text.',
                'criteria': {'preference': 'Explicit standing user preference.', 'decision': 'Explicit user decision with continuing relevance.',
                             'correction': 'Explicit user revision of a prior preference or decision.', 'other': 'Transient request, ordinary conversation, or observed evidence.'}}
            questions['replaces:' + identifier] = {'type': 'choice',
                'instructions': 'Select an existing remembered source only if this USER source explicitly replaces that same preference/decision. Unrelated facts never replace each other.',
                'criteria': {'none': 'No explicit replacement', **remembered, **earlier}}
            earlier[identifier] = turn['user_text'][:1000]
        payload = {'model': 'jev-latest', 'state': {
            'user_sources': {turn['turn_id']: turn['user_text'] for turn in candidates},
            'remembered_user_sources': remembered}, 'questions': questions}
        if encoded_size(payload) > 65536:
            raise ValueError('Older user sources exceed the bounded continuity judgment; exact records remain available')
        result = self.evaluate(payload)['answers']
        return [{'source_turn_id': turn['turn_id'], 'category': result['remember:' + turn['turn_id']]['choice'],
                 'supersedes': None if result['replaces:' + turn['turn_id']]['choice'] == 'none' else result['replaces:' + turn['turn_id']]['choice']}
                for turn in candidates]

    def session_group(self, session):
        name, group = tmux(self.socket, "display-message", "-p", "-t", f"={session}:",
                           "#{session_name}\t#{session_group}").split("\t", 1)
        if name != session:
            raise ValueError(f"Tmux session {session!r} is not available")
        return group or name

    def readback_agents(self):
        windows = tmux(self.socket, 'list-windows', '-t', f'={self.source_session}',
                       '-F', '#{window_id}\t#{window_name}')
        agents = []
        for row in windows.splitlines():
            window, name = row.split('\t', 1)
            panes = self.panes(window)
            for number, pane in enumerate(panes, 1):
                if not pane['agent']:
                    continue
                label = name if len(panes) == 1 else f'{name}, pane {pane.get("number", number)}'
                agents.append({'socket': self.socket, 'window_id': window, 'pane_id': pane['id'],
                               'provider': pane['provider'], 'thread_id': pane['thread_id'],
                               'process': pane['process'], 'run_dir': str(self.log.parent), 'label': label,
                               'tab_name': name})
        return agents

    def observe(self, view_tab=None, view_pane=None, *, target_only=False):
        rows = tmux(self.socket, "list-windows", "-t", f"={self.view_session}", "-F",
                    "#{window_id}\t#{window_index}\t#{window_name}\t#{window_active}"
                    "\t#{window_activity}")
        tabs = []
        selected = None
        for row in rows.splitlines():
            window_id, index, name, active, activity = row.split("\t")
            if target_only and window_id != view_tab:
                continue
            panes = self.panes(window_id)
            codex = any(pane['codex'] for pane in panes)
            state = activity_state(panes)
            tabs.append({"id": window_id, "index": int(index), "name": name,
                         "codex": codex, 'agent': any(pane.get('agent') or pane['codex'] for pane in panes), "panes": panes,
                         "state": state,
                         "activity": int(activity or 0)})
            if active == "1":
                selected = window_id
        if self.independent_selection and not target_only:
            if self.selected_window not in {tab["id"] for tab in tabs}:
                self.selected_window = selected
            selected = self.selected_window
        tabs, groups = self.groups.view(tabs)
        if view_tab in {tab['id'] for tab in tabs}:
            selected = view_tab
        visible = next(tab for tab in tabs if tab['id'] == selected)['panes']
        if view_pane in {pane['id'] for pane in visible}:
            for pane in visible:
                pane['active'] = pane['id'] == view_pane
        for pane in visible:
            pane['conversation_history'] = bool(pane.get('thread_id'))
            pane['terminal_ansi'] = tmux(self.socket, 'capture-pane', '-p', '-e', '-S', '-', '-t', pane['id'])
            pane['remote_scroll'] = pane['command'] == 'codex' and tmux(
                self.socket, 'display-message', '-p', '-t', pane['id'], '#{alternate_on}') == '1'
        active = next(pane for pane in visible if pane['active'])
        terminal_ansi = active['terminal_ansi']
        terminal = re.sub(r"\x1b\[[0-9;:]*m", "", terminal_ansi)
        return {"tabs": tabs, "groups": groups, "selected": selected,
                "selected_pane": active['id'],
                "terminal": terminal, "terminal_ansi": terminal_ansi}

    def panes(self, window):
        fields = ('pane_id', 'pane_index', 'pane_active', 'pane_pid', 'pane_current_command',
                  'pane_current_path', 'pane_left', 'pane_top', 'pane_width', 'pane_height',
                  '@agent_handoff_id', '@agent_handoff_role', '@agent_handoff_peer', 'pane_title')
        rows = tmux(self.socket, 'list-panes', '-t', f'{self.view_session}:{window}', '-F',
                    '\t'.join('#{' + field + '}' for field in fields))
        panes = []
        for row in rows.splitlines():
            values = dict(zip(fields, row.split('\t'), strict=True))
            identity = process_identity(values['pane_pid'], title=values['pane_title'])
            command = values['pane_current_command']
            thread_id = identity['thread_id'] if command == 'codex' else None
            binding = read_binding(self.log.parent, identity['process']) if command == 'claude' else None
            if binding:
                thread_id = binding['session_id']
            state = None
            activity = None
            if command in ('claude', 'codex'):
                activity = self.activity.read({'provider': command, 'thread_id': thread_id,
                    'process': identity['process'], 'run_dir': str(self.log.parent),
                    'socket': self.socket, 'window_id': window, 'pane_id': values['pane_id']})
                state = activity['state']
            panes.append({
                'id': values['pane_id'], 'number': len(panes) + 1,
                'active': values['pane_active'] == '1', 'command': command, 'title': values['pane_title'],
                'workspace': values['pane_current_path'], 'thread_id': thread_id,
                'codex': command == 'codex' and bool(thread_id), 'agent': bool(thread_id),
                'provider': command if command in ('codex', 'claude') else None,
                'state': state,
                'activity': activity,
                'process': identity['process'],
                'tracking': ('lifecycle_hooks' if binding else 'unresolved') if command == 'claude'
                            else identity.get('tracking', 'unresolved') if command == 'codex' else None,
                'identity': f"{identity['process']}:{command}:{thread_id or ''}",
                'handoff': {key: values['@agent_handoff_' + key] for key in ('id', 'role', 'peer')},
                **{key: int(values['pane_' + key]) for key in ('left', 'top', 'width', 'height')},
            })
        if self.independent_selection:
            selected = self.selected_panes.get(window)
            if selected not in {pane["id"] for pane in panes}:
                selected = next(pane["id"] for pane in panes if pane["active"])
                self.selected_panes[window] = selected
            for pane in panes:
                pane["active"] = pane["id"] == selected
        return panes

    def focus(self, window, pane=None):
        if self.independent_selection:
            self.selected_window = window
            if pane is not None:
                self.selected_panes[window] = pane
        else:
            focus(self.socket, window, pane, self.view_session)

    def validate_pane(self, window, pane, identity=None):
        windows = tmux(self.socket, 'list-windows', '-t', f'={self.source_session}',
                       '-F', '#{window_id}').splitlines()
        if window not in windows:
            raise ValueError('That tab is no longer available')
        live = next((item for item in self.panes(window) if item['id'] == pane), None)
        if live is None or (identity is not None and live['identity'] != identity):
            raise ValueError('That pane or conversation changed; refresh and try again')
        return live

    def state(self, view_tab=None, view_pane=None):
        snapshot = self.observe(view_tab, view_pane) if view_tab is not None else self.observe()
        if getattr(self, "visual", None):
            for tab in snapshot["tabs"]:
                tab["workspace_id"] = self.visual.workspace(tab["id"])
        return {**snapshot, "latest": {key: value for key, value in self.latest.items()
                           if key not in ('before', 'after', 'input', 'response', 'execution')} if self.latest else None,
                "read_output": self.read_output,
                'pending_close': self.pending_close,
                'pending_clarification': self.pending_clarification,
                'request_results': list(self.recent_requests.values()),
                'reply_notices': self.reply_watch.view(),
                'job_notices': [notice for notice in self.jarvis.state.snapshot()['notices'].values() if not notice.get('consumed')],
                'target': {'source_session': self.source_session,
                           'view_session': self.view_session},
                "voice": self.voice.config(),
                "api_configured": bool(os.environ.get("TYPESAFE_API_KEY"))}

    def submit_literal(self, request, source='typed', request_id=None, capture_target=None):
        if not isinstance(request, str) or not request.strip():
            raise ValueError('A nonempty message is required')
        if not isinstance(request_id, str) or not request_id:
            raise ValueError('A nonempty request ID is required')
        if (not isinstance(capture_target, dict) or set(capture_target) != {'tab', 'pane', 'identity'}
                or not all(isinstance(value, str) and value for value in capture_target.values())):
            raise ValueError('Select an exact conversation before sending')
        with self.lock:
            fingerprint = copy.deepcopy((request, source, capture_target, 'literal'))
            if request_id in self.direct_inputs:
                if self.direct_inputs[request_id] != fingerprint:
                    raise ValueError('Request ID already belongs to different submitted input')
                return copy.deepcopy(self.direct_receipts[request_id])
            self.direct_inputs[request_id] = fingerprint
            started = time.monotonic()
            event = {'timestamp': datetime.now(timezone.utc).isoformat(), 'request': request,
                     'source': source, 'request_id': request_id, 'action': 'send_message',
                     'input': None, 'response': None, 'target': capture_target['tab'],
                     'pane': capture_target['pane'], 'before': None, 'after': None,
                     'outcome': 'error', 'error': None, 'delivery': 'not_attempted'}
            try:
                with self.input_lock:
                    pane = self.validate_pane(capture_target['tab'], capture_target['pane'], capture_target['identity'])
                    if not pane.get('agent') or not pane.get('thread_id'):
                        raise ValueError('This pane has no confirmed agent conversation. Your words were not sent.')
                    before = self.observe(capture_target['tab'], capture_target['pane'], target_only=True)
                    event['before'] = before
                    tab = next(tab for tab in before['tabs'] if tab['id'] == capture_target['tab'])
                    event['target_label'] = f"{tab['name']} · pane {pane['number']}"
                    agent = {'socket': self.socket, 'window_id': capture_target['tab'], 'pane_id': pane['id'],
                             'view_session': self.view_session, 'preserve_focus': self.independent_selection,
                             'run_dir': str(self.log.parent),
                             **{key: pane[key] for key in ('provider', 'thread_id', 'process', 'workspace')}}
                    event['execution'] = {'agent': agent, 'text': request, 'source_text': request, 'form': 'verbatim'}
                    self.deliver(agent, request, event)
                    event['outcome'] = 'ok'
            except Exception as error:
                event['error'] = f'{type(error).__name__}: {error}'
            try:
                event['after'] = self.observe(capture_target['tab'], capture_target['pane'], target_only=True)
            except Exception as error:
                event['observation_error'] = str(error)
            event['elapsed_ms'] = round((time.monotonic() - started) * 1000)
            self.direct_receipts[request_id] = copy.deepcopy(event)
            self.record_event(event)
            return event

    def submit(self, request, source="typed", request_id=None, capture_target=None, on_text=None,
               attention_target=None):
        if request_id is not None and (not isinstance(request_id, str) or not request_id):
            raise ValueError("A nonempty request ID string is required")
        with self.lock:
            if request_id:
                fingerprint = copy.deepcopy((request, source, capture_target, attention_target))
                if request_id in self.direct_inputs:
                    if self.direct_inputs[request_id] != fingerprint:
                        raise ValueError("Request ID already belongs to different submitted input")
                    return copy.deepcopy(self.direct_receipts[request_id])
                self.direct_inputs[request_id] = fingerprint
            self.pending_close = None
            started = time.monotonic()
            event = {"timestamp": datetime.now(timezone.utc).isoformat(), "request": request,
                     "source": source, "request_id": request_id,
                     "input": None, "response": None, "action": None, "target": None,
                     "before": None, "after": None, "outcome": "error", "error": None,
                     "delivery": "not_attempted"}
            try:
                before = self.observe()
                event["before"] = before
                if capture_target:
                    self.validate_pane(capture_target['tab'], capture_target['pane'], capture_target['identity'])
                    before = self.observe(capture_target['tab'], capture_target['pane'])
                    event['before'] = before
                if self.pending_clarification:
                    pending = self.pending_clarification
                    event['input'] = jev.clarification_question(request, pending)
                    event['response'] = self.evaluate(event['input'])
                    resolution = event['response']['answers']['resolution']['choice']
                    if resolution != 'new_request':
                        return self._resolve_clarification(pending['id'], resolution, event)
                    self.pending_clarification = None
                routing_tabs = [
                    {**{key: tab[key] for key in ("id", "index", "name", "codex", 'agent')},
                     'agent': any(pane['command'] in ('codex', 'claude') or pane.get('agent') for pane in tab['panes']),
                     'panes': [{**{key: pane[key] for key in
                                ('id', 'number', 'active', 'command', 'codex', 'thread_id', 'handoff')},
                                'agent': bool(pane['command'] in ('codex', 'claude') or pane.get('agent')),
                                'identity_ready': bool(pane['thread_id']), 'provider': pane.get('provider')}
                               for pane in tab['panes']]}
                    for tab in before["tabs"]
                ]
                event["input"] = jev.question(request, routing_tabs, before["selected"])
                if attention_target is not None:
                    event['input']['state']['attention_target'] = attention_target
                event["routing_steps"] = []
                response = jev.interpret(event["input"], self.evaluate, event["routing_steps"])
                event["response"] = response
                event['boundary_refinement'] = jev.refine_boundaries(event['input'], response, self.evaluate)
                action = event["action"] = response["answers"]["action"]["choice"]
                if action not in event['input']['questions']['action']['criteria']:
                    raise ValueError('Jev selected an action outside this request envelope')
                tabs = {tab["id"]: tab for tab in before["tabs"]}

                def target_pane():
                    target = response['answers']['target']['choice']
                    if target not in tabs:
                        raise ValueError('No recipient was resolved. Your words were not sent.')
                    tab = tabs[target]
                    pane_id = response['answers'][f'pane:{target}']['choice']
                    pane = next((pane for pane in tab['panes'] if pane['id'] == pane_id), None)
                    if pane is None:
                        raise ValueError('No matching pane in the requested tab')
                    self.validate_pane(target, pane_id, pane['identity'])
                    event.update(target=target, pane=pane_id,
                                 target_label=f"{tab['name']} · pane {pane['number']}")
                    return tab, pane

                def select():
                    tab, pane = target_pane()
                    self.focus(tab['id'], pane['id'])
                    event['view_target'] = {'tab': tab['id'], 'pane': pane['id'], 'identity': pane['identity']}

                def no_action():
                    target = response['answers'].get('target', {}).get('choice')
                    tab = tabs.get(target)
                    if tab and not tab.get('agent') and any(
                            pane['command'] in ('codex', 'claude') for pane in tab['panes']):
                        event['output'] = (f"No action taken. {tab['name']}'s conversation identity is unavailable. "
                                           "Your words are saved; nothing was sent.")

                def close():
                    target = response['answers']['target']['choice']
                    tab = tabs[target]
                    scope = response['answers']['close_scope']['choice'] if action == 'clarify_close' else (
                        'tab' if action == 'close_tab' else 'pane')
                    if scope not in ('tab', 'pane'):
                        raise ValueError('Unknown shutdown scope')
                    if scope == 'tab':
                        event.update(target=target, target_label=tab['name'])
                        identities = {pane['id']: pane['identity'] for pane in tab['panes']}
                        pane_id = None
                        label = f"tab {tab['name']} and all {len(tab['panes'])} pane(s)"
                        closing = tab['panes']
                    else:
                        _, pane = target_pane()
                        identities = {pane['id']: pane['identity']}
                        pane_id = pane['id']
                        label = f"{tab['name']}, pane {pane['number']}"
                        if pane['handoff']['role']:
                            label += f" ({pane['handoff']['role']})"
                        closing = [pane]
                    if any(pane['command'] in ('codex', 'claude') and not pane['thread_id'] for pane in closing):
                        raise ValueError('Agent conversation identity is unresolved; use the manual pane control or relaunch with identity tracking')
                    proposal = {'id': uuid.uuid4().hex, 'action': 'close_' + scope, 'tab': target,
                                'pane': pane_id, 'identities': identities, 'label': label}
                    if action == 'clarify_close':
                        _, recipient = target_pane()
                        message = jev.message_text(request, event['input'], response, 'clarification') if recipient.get('agent') or recipient['codex'] else None
                        self.pending_clarification = {
                            'id': uuid.uuid4().hex, 'request': request, 'message': message,
                            'tab': target, 'pane': recipient, 'recipient': event['target_label'],
                            'close': proposal,
                        }
                        event['clarification_required'] = True
                        event['output'] = self.clarification_text(self.pending_clarification)
                    else:
                        self.pending_close = proposal
                        event['confirmation_required'] = True
                        event['output'] = f'Confirm shutting down {label}. Its running processes will end.'

                def agent_action():
                    tab, pane = target_pane()
                    target = tab['id']
                    if not (pane.get('agent') or pane['codex']):
                        raise ValueError(f"{tab['name']}'s conversation is not available yet. Your words are saved.")
                    agent = {'socket': self.socket, 'window_id': target, 'pane_id': pane['id'],
                             'view_session': self.view_session,
                             'preserve_focus': self.independent_selection,
                             'provider': pane.get('provider') or 'codex', 'run_dir': str(self.log.parent),
                             **{key: pane[key] for key in ('thread_id', 'process', 'workspace')}}
                    if self.independent_selection and action in ('read_reply', 'interrupt_turn'):
                        self.focus(target, pane["id"])
                    event["execution"] = {"agent": agent}
                    if action == "send_message":
                        text = jev.message_text(request, event["input"], response)
                        delivery = prepare_message(request, text, response["answers"]["message_form"]["choice"], tabs[target]["name"])
                        event["execution"].update(delivery)
                        with self.input_lock:
                            self.deliver(agent, delivery['text'], event)
                    elif action == "interrupt_turn":
                        event["output"] = interrupt_turn(self.socket, agent)
                    elif action == "ask_session":
                        result = ask_session(self.socket, agent, request, **({'on_text': on_text} if on_text else {}))
                        event["execution"]["observation"] = result
                        event["output"] = result["text"]
                        self.read_output = {"target": event['target_label'], "text": event["output"],
                                            "kind": "session answer", "observed_at": result["snapshot"]["observed_at"]}
                    else:
                        event["output"] = read_reply(self.socket, agent)
                        self.read_output = {"target": event['target_label'], "text": event["output"]}
                        item = next((item for item in self.attention.view(self.observe()['tabs'], include_heard=True)
                                     if item['tab'] == target and item['pane'] == pane['id']
                                     and item['text'] == event['output']), None)
                        if item:
                            event['heard_reply'] = self.attention.reference(item)

                def workspace_action():
                    tab, pane = target_pane()
                    captured = {'tab': tab['id'], 'pane': pane['id'], 'identity': pane['identity']}
                    if capture_target and (captured['tab'], captured['pane']) == (capture_target['tab'], capture_target['pane']):
                        captured['identity'] = capture_target['identity']
                    operation = 'command' if action == 'agent_command' else 'launch'
                    arguments = ({'command': command_text(request, self.evaluate)} if operation == 'command' else
                                 {'overrides': launch_overrides(request, self.evaluate), 'group_id': tab['group_id']})
                    result = self.workspace_actions.run(request_id or uuid.uuid4().hex, operation, captured, arguments)
                    event['control_result'] = result
                    if result.get('status') in ('submitted', 'uncertain'):
                        event['delivery'] = result['status']
                    event['output'] = result.get('output') or result.get('error') or (
                        'Specify launch settings: ' + ', '.join(result.get('missing_settings', [])))
                    if result.get('ok') and operation == 'launch':
                        event['output'] = 'New agent conversation confirmed.'
                        event['view_target'] = {key: result[key] for key in ('tab', 'pane', 'identity')}
                    if not result.get('ok'):
                        raise ValueError(event['output'])

                {**{name: lambda: self.attention_action(action, attention_target, event)
                    for name in jev.ATTENTION_ACTIONS},
                 "select_tab": select, "list_tabs": lambda: None,
                 "create_tab": workspace_action, "agent_command": workspace_action,
                 "close_tab": close, "close_pane": close, 'clarify_close': close,
                 "send_message": agent_action, "read_reply": agent_action,
                 "interrupt_turn": agent_action, "ask_session": agent_action,
                 "no_action": no_action}[action]()
                event["outcome"] = "ok"
            except Exception as error:
                event["error"] = f"{type(error).__name__}: {error}"
                if isinstance(error, jev.ProviderError):
                    event["provider_error"] = error.provider_error
            try:
                event["after"] = self.observe()
            except Exception as error:
                event['observation_error'] = str(error)
            event["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            if request_id:
                self.direct_receipts[request_id] = copy.deepcopy(event)
            self.record_event(event)
            return event

    def attention_action(self, action, reference, event):
        snapshot = self.observe()
        if action in ('recommend_next', 'list_ready'):
            items = self.attention.view(snapshot['tabs'], include_heard=True)
            self.attention.classify(items, self.evaluate)
            items = self.attention.view(self.observe()['tabs'])
            event['recommendation'] = self.attention.reference(items[0]) if items else None
            if not items:
                event['output'] = 'No chats are waiting for your input or have unread replies right now.'
            elif action == 'recommend_next':
                first = items[0]
                reason = 'it needs your input' if first['needs_input'] else 'it has the oldest unread reply'
                event['output'] = f"You have {len(items)} chat{'s' if len(items) != 1 else ''} ready. Start with {first['label']}. {reason.capitalize()}."
            else:
                event['output'] = f"You have {len(items)} chat{'s' if len(items) != 1 else ''} ready. " + ' '.join(
                    item['label'] + (' needs your input.' if item['needs_input'] else ' has an unread reply.')
                    for item in items)
            return
        if not isinstance(reference, dict):
            raise ValueError('Ask what is next first so I know which chat you mean.')
        item = next((item for item in self.attention.view(snapshot['tabs'], include_heard=True)
                     if self.attention.reference(item) == reference), None)
        if item is None:
            raise ValueError('That recommendation changed or is no longer available. Ask what is next again.')
        self.validate_pane(item['tab'], item['pane'], item['identity'])
        event.update(target=item['tab'], pane=item['pane'], target_label=item['label'])
        if action == 'select_recommended':
            self.focus(item['tab'], item['pane'])
            event['output'] = 'Switched to ' + item['label'] + '.'
        else:
            if not item['text']:
                raise ValueError('That agent needs your input but has no completed reply to read. Say go there to inspect it.')
            event['output'] = item['text']
            event['heard_reply'] = self.attention.reference(item)
            self.read_output = {'target': item['label'], 'text': item['text']}
            self.focus(item['tab'], item['pane'])
        event['recommendation'] = reference

    def heard_reply(self, reference):
        if 'notice_id' in reference:
            notice = next((item for item in self.reply_watch.view() if item['id'] == reference['notice_id']), None)
            if not notice:
                return
            self.validate_pane(notice['tab'], notice['pane'], notice['identity'])
            item = next((item for item in self.attention.view(self.observe()['tabs'], include_heard=True)
                         if all(item.get(key) == notice.get(key) for key in ('tab', 'pane', 'identity', 'turn_id', 'text'))), None)
            if item:
                self.attention.heard(item['id'])
            return
        self.validate_pane(reference['tab'], reference['pane'], reference['identity'])
        item = next((item for item in self.attention.view(self.observe()['tabs'], include_heard=True)
                     if all(item[key] == reference[key] for key in ('id', 'tab', 'pane', 'identity'))), None)
        if item:
            self.attention.heard(item['id'])

    def deliver(self, agent, text, event):
        if getattr(self, 'providers', None):
            self.providers.bind_reference(event.get('request_id'), agent, text)
        baseline = None
        if event.get('source') in ('typed', 'voice', 'manual_clarification'):
            try:
                baseline = {turn['id'] for turn in reply_history(agent)['turns']}
            except (RuntimeError, OSError, ValueError) as error:
                event['reply_watch_error'] = str(error)
        event['delivery'] = 'uncertain'
        send_message(self.socket, agent, text)
        event['delivery'] = 'submitted'
        self.attention.answered(agent)
        if baseline is not None:
            self.reply_watch.start(agent, baseline, text, event['target_label'], event.get('request_id'))

    def record_event(self, event):
        stored = self.event_for_log(event) if self.redact_terminal_logs else event
        with self.log.open('a') as stream:
            stream.write(json.dumps(stored) + '\n')
        self.latest = event
        if event.get('request_id'):
            self.recent_requests[event['request_id']] = {
                key: event[key] for key in ('request_id', 'timestamp', 'outcome', 'action',
                                          'target', 'target_label', 'delivery', 'error', 'output', 'reply_watch_error',
                                          'recommendation', 'heard_reply') if key in event}
            self.recent_requests[event['request_id']]['delivered_text'] = event.get('execution', {}).get('text')
            while len(self.recent_requests) > 50:
                self.recent_requests.pop(next(iter(self.recent_requests)))

    @staticmethod
    def event_for_log(event):
        stored = copy.deepcopy(event)
        for key in ('before', 'after'):
            snapshot = stored.get(key)
            if not isinstance(snapshot, dict):
                continue
            snapshot.pop('terminal', None)
            snapshot.pop('terminal_ansi', None)
            for tab in snapshot.get('tabs', []):
                for pane in tab.get('panes', []):
                    pane.pop('terminal_ansi', None)
        execution = stored.get('execution')
        observation = execution.get('observation') if isinstance(execution, dict) else None
        if isinstance(observation, dict):
            execution['observation'] = {
                key: observation[key] for key in (
                    'observed_at', 'thread_id', 'provider', 'live_working_indicator',
                    'history_truncated', 'history_error', 'history_missing', 'capture_ms'
                ) if key in observation
            }
        return stored

    @staticmethod
    def clarification_text(pending):
        if pending['message'] is None:
            return f"Shut down {pending['close']['label']}? This pane cannot receive agent messages."
        return (f"Send {pending['message']!r} to {pending['recipient']}, "
                f"or shut down {pending['close']['label']}?")

    def _resolve_clarification(self, request_id, choice, event):
        pending = self.pending_clarification
        if pending is None or pending['id'] != request_id:
            raise ValueError('That clarification is no longer pending')
        if choice not in ('send', 'shutdown', 'cancel', 'unclear'):
            raise ValueError('Unknown clarification choice')
        event.setdefault('delivery', 'not_attempted')
        event.update(clarification_id=request_id, original_request=pending['request'],
                     target=pending['tab'], pane=pending['pane']['id'],
                     target_label=pending['recipient'], outcome='ok', error=None)
        if choice != 'unclear':
            self.pending_clarification = None
        try:
            if choice == 'send':
                event['action'] = 'send_message'
                pane = pending['pane']
                if pending['message'] is None:
                    raise ValueError('This pane cannot receive agent messages')
                agent = {'socket': self.socket, 'window_id': pending['tab'], 'pane_id': pane['id'],
                         'view_session': self.view_session,
                             'preserve_focus': self.independent_selection,
                         'provider': pane.get('provider') or 'codex', 'run_dir': str(self.log.parent),
                         **{key: pane[key] for key in ('thread_id', 'process', 'workspace')}}
                event['execution'] = {'agent': agent, 'text': pending['message'],
                                      'source_text': pending['message'], 'form': 'verbatim'}
                with self.input_lock:
                    self.validate_pane(pending['tab'], pane['id'], pane['identity'])
                    if self.independent_selection:
                        self.focus(pending['tab'], pane['id'])
                    self.deliver(agent, pending['message'], event)
            elif choice == 'shutdown':
                proposal = pending['close']
                event.update(action=proposal['action'], pane=proposal['pane'], target_label=proposal['label'])
                if proposal['action'] == 'close_tab':
                    live = {p['id']: p['identity'] for p in self.panes(proposal['tab'])}
                    if live != proposal['identities']:
                        raise ValueError('The tab panes changed; ask again')
                for pane, identity in proposal['identities'].items():
                    self.validate_pane(proposal['tab'], pane, identity)
                self.pending_close = proposal
                event['confirmation_required'] = True
                event['output'] = f"Confirm shutting down {proposal['label']}. Its running processes will end."
            elif choice == 'cancel':
                event['action'] = 'cancel_clarification'
            else:
                event.update(action='clarify_close', clarification_required=True,
                             output=self.clarification_text(pending))
        except Exception as error:
            event.update(outcome='error', error=f'{type(error).__name__}: {error}')
        try:
            event['after'] = self.observe()
        except Exception as error:
            event['observation_error'] = str(error)
        self.record_event(event)
        return event

    def resolve_clarification(self, request_id, choice):
        with self.lock:
            event = {'timestamp': datetime.now(timezone.utc).isoformat(), 'source': 'manual_clarification',
                     'request': choice, 'before': self.observe()}
            result = self._resolve_clarification(request_id, choice, event)
            if result['outcome'] != 'ok':
                raise ValueError(result['error'])
            return self.state()

    def confirm_close(self, request_id, cancel=False):
        with self.lock:
            pending = self.pending_close
            if pending is None or pending['id'] != request_id:
                raise ValueError('That close request is no longer pending')
            self.pending_close = None
            event = {'timestamp': datetime.now(timezone.utc).isoformat(), 'source': 'manual_confirmation',
                     'request': ('Cancel' if cancel else 'Confirm') + ' closing ' + pending['label'],
                     'action': 'cancel_close' if cancel else pending['action'], 'target': pending['tab'],
                     'pane': pending['pane'], 'target_label': pending['label'], 'outcome': 'ok', 'error': None,
                     'close_request_id': request_id, 'before': self.observe()}
            try:
                if not cancel:
                    if pending['action'] == 'close_tab':
                        self.close_tab(pending['tab'], pending['identities'])
                    else:
                        self.close_pane(pending['tab'], pending['pane'], pending['identities'][pending['pane']])
            except Exception as error:
                event.update(outcome='error', error=str(error))
                raise
            finally:
                event['after'] = self.observe()
                self.record_event(event)
            return self.state()

    def select_tab(self, window_id, pane_id=None):
        before = self.observe()
        if window_id not in {tab["id"] for tab in before["tabs"]}:
            raise ValueError("That tab is no longer available")
        if pane_id is not None:
            self.validate_pane(window_id, pane_id)
        self.focus(window_id, pane_id)
        return self.state()

    def conversation_history(self, tab, pane, identity, before=None, agent_id=None):
        if not isinstance(identity, str) or not identity:
            raise ValueError('An exact conversation identity is required')
        if before is not None and (not isinstance(before, str) or len(before) > 8192):
            raise ValueError('Invalid history position')
        live = self.validate_pane(tab, pane, identity)
        if not live.get('thread_id'):
            raise ValueError('Conversation identity is unavailable; retry when it is identified')
        if agent_id is not None:
            activity = self.activity.read(live)
            if not isinstance(agent_id, str) or live['provider'] != 'codex' or agent_id not in {child['id'] for child in activity.get('agents', [])}:
                raise ValueError('Subagent does not belong to this conversation')
        binding = read_binding(self.log.parent, live['process']) if live['provider'] == 'claude' else None
        result = conversation_page(live['provider'], agent_id or live['thread_id'], binding, before)
        self.validate_pane(tab, pane, identity)
        return {'identity': identity, 'turns': display_turns(result.get('turns', []), before), 'before': result.get('nextCursor'),
                'missing': result.get('history_missing', False)}

    def conversation_details(self, tab, pane, identity, turn_id, item_index, item_key, before=None, offset=0):
        if not isinstance(identity, str) or not identity:
            raise ValueError('An exact conversation identity is required')
        live = self.validate_pane(tab, pane, identity)
        if not live.get('thread_id'):
            raise ValueError('Conversation identity is unavailable; retry when it is identified')
        binding = read_binding(self.log.parent, live['process']) if live['provider'] == 'claude' else None
        result = conversation_details(live['provider'], live['thread_id'], binding, before,
                                      turn_id=turn_id, item_index=item_index, item_key=item_key, offset=offset)
        self.validate_pane(tab, pane, identity)
        return {'identity': identity, **result}

    def scroll_terminal(self, tab, pane, identity, direction):
        if not isinstance(identity, str) or not identity:
            raise ValueError('An exact pane identity is required')
        if direction not in ('up', 'down'):
            raise ValueError('Choose a scroll direction')
        with self.input_lock:
            live = self.validate_pane(tab, pane, identity)
            if live['command'] != 'codex' or tmux(
                    self.socket, 'display-message', '-p', '-t', pane, '#{alternate_on}') != '1':
                raise ValueError('This pane no longer uses fullscreen scrolling')
            tmux(self.socket, 'send-keys', '-t', pane, 'PPage' if direction == 'up' else 'NPage')
        return {'submitted': True}

    def terminal_input(self, window_id, text=None, key=None, pane_id=None, identity=None):
        if not isinstance(window_id, str):
            raise ValueError("A tab id is required")
        if (text is None) == (key is None):
            raise ValueError("Send exactly one of text or key")
        if text is not None and (not isinstance(text, str) or not text or len(text) > 4096):
            raise ValueError("Terminal text must contain 1 to 4096 characters")
        if key is not None and key not in TERMINAL_KEYS:
            raise ValueError("Unsupported terminal key")
        with self.input_lock:

            if pane_id is None or identity is None:
                raise ValueError('An explicit pane id and identity are required')
            self.validate_pane(window_id, pane_id, identity)
            pane = pane_id
            if text is not None and any(character in text for character in "\r\n\t"):
                buffer = "jev-input-" + uuid.uuid4().hex
                tmux(self.socket, "load-buffer", "-b", buffer, "-", input=text)
                tmux(self.socket, "paste-buffer", "-b", buffer, "-d", "-p", "-t", pane)
            elif text is not None:
                tmux(self.socket, "send-keys", "-t", pane, "-l", text)
            else:
                tmux(self.socket, "send-keys", "-t", pane, key)
            return self.state(window_id, pane_id)

    def close_pane(self, window, pane, identity):
        with self.input_lock:
            return self.close_pane_locked(window, pane, identity)

    def close_pane_locked(self, window, pane, identity):
        self.validate_pane(window, pane, identity)
        self.check_last_pane(window)
        tmux(self.socket, 'kill-pane', '-t', pane)
        return self.state()

    def check_last_pane(self, window, whole_tab=False):
        windows = tmux(self.socket, 'list-windows', '-t', f'={self.source_session}',
                       '-F', '#{window_id}').splitlines()
        if len(windows) == 1 and (whole_tab or len(self.panes(window)) == 1):
            raise ValueError('Keep one sandbox tab open; create another tab before closing this one')

    def close_tab(self, window, identities):
        with self.input_lock:
            state = self.observe()
            tab = next((tab for tab in state['tabs'] if tab['id'] == window), None)
            if tab is None or {pane['id']: pane['identity'] for pane in tab['panes']} != identities:
                raise ValueError('The tab panes changed; refresh and try again')
            self.check_last_pane(window, whole_tab=True)
            tmux(self.socket, 'kill-window', '-t', f'{self.source_session}:{window}')
            return self.state()

    def create_group(self, name):
        state = self.observe()
        self.groups.create(name, state["tabs"])
        return self.state()

    def rename_group(self, group_id, name):
        if not isinstance(group_id, str):
            raise ValueError("A tab group id is required")
        state = self.observe()
        self.groups.rename(group_id, name, state["tabs"])
        return self.state()

    def move_tab(self, window_id, group_id, before=None):
        if not isinstance(window_id, str) or not isinstance(group_id, str):
            raise ValueError("A tab id and tab group id are required")
        if before is not None and not isinstance(before, str):
            raise ValueError("The tab position must be a tab id or null")
        state = self.observe()
        self.groups.move(window_id, group_id, before, state["tabs"])
        return self.state()

    def rename_tab(self, window_id, name):
        name = clean_name(name, "tab")
        state = self.observe()
        if window_id not in {tab["id"] for tab in state["tabs"]}:
            raise ValueError("That tab is no longer available")
        tmux(self.socket, "rename-window", "-t", f"{self.source_session}:{window_id}", name)
        return self.state()

    def create_tab(self, name, group_id, source=None):
        name = clean_name(name, "tab")
        if not isinstance(group_id, str):
            raise ValueError("A tab group id is required")
        before = self.observe()
        if group_id not in {group["id"] for group in before["groups"]}:
            raise ValueError("That tab group is no longer available")
        if source is None:
            cwd = tmux(self.socket, "display-message", "-p", "-t",
                       f"{self.source_session}:{before['selected']}", "#{pane_current_path}")
        else:
            if not isinstance(source, dict) or set(source) != {'tab', 'pane', 'identity'}:
                raise ValueError('An exact source pane is required')
            cwd = self.validate_pane(source['tab'], source['pane'], source['identity'])['workspace']
        shell = os.environ.get("SHELL") or "/bin/sh"
        command = shlex.join(["env", "-u", "TYPESAFE_API_KEY", "-u", "ELEVENLABS_API_KEY",
                              shell, "-l"])
        window_id = tmux(self.socket, "new-window", "-d", "-P", "-F", "#{window_id}",
                         "-t", f"{self.source_session}:", "-n", name, "-c", cwd, command)
        current = self.observe()
        self.groups.move(window_id, group_id, None, current["tabs"])
        self.focus(window_id)
        return self.state()

    def start_agent(self, tab, pane, identity, provider):
        if provider not in ('codex', 'claude'):
            raise ValueError('Choose Codex or Claude')
        if not isinstance(identity, str) or not identity:
            raise ValueError('An exact shell pane identity is required')
        with self.input_lock:
            live = self.validate_pane(tab, pane, identity)
            if live['agent'] or live['command'] not in ('sh', 'bash', 'zsh', 'fish'):
                raise ValueError('Select a shell tab before starting an agent')
            command = (shlex.join(['codex', '--no-daemon', '--no-alt-screen', *CODEX_IDENTITY_CONFIG])
                       if provider == 'codex' else interactive_command(self.socket, self.log.parent))
            tmux(self.socket, 'send-keys', '-t', pane, command, 'Enter')
        return {'submitted': True}


def make_server(playground, port=0, public_origin=None):
    visual = VisualWorkspace(playground) if playground is not None else None
    if playground is not None:
        playground.push.configure_origin(public_origin)
        playground.visual = visual
        playground.browser = create_browser(visual)
        playground.providers = ManagedProviders(playground)
        playground.apps = ManagedApps(playground)
    def diagnostic(stage, **fields):
        try:
            if getattr(playground, 'diagnostics', None):
                playground.diagnostics.record(stage, **fields)
        except Exception:
            pass

    class Handler(BaseHTTPRequestHandler):
        def send(self, code, body, content_type="application/json", headers=None):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if urlsplit(self.path).path in ("/", "/workspace") and content_type.startswith("text/html"):
                self.send_header("Content-Security-Policy", "frame-src 'self' blob:; frame-ancestors 'none'")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def start_stream(self):
            self.send_response(200)
            self.send_header('Content-Type', 'application/x-ndjson')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Accel-Buffering', 'no')
            self.end_headers()

        def stream_event(self, type, **data):
            self.wfile.write((json.dumps({'type': type, **data}) + '\n').encode())
            self.wfile.flush()

        def local_request(self):
            host = f"127.0.0.1:{self.server.server_port}"
            origin = f"http://{host}"
            if public_origin and self.headers.get("Host") == public_origin.removeprefix("https://"):
                origin = public_origin
                if self.command == "POST" and not self.headers.get("Origin"):
                    return False
            elif self.headers.get("Host") != host:
                return False
            return self.headers.get("Origin", origin) == origin

        def do_GET(self):
            if self.headers.get("X-Jev-Managed-Browser") == "1":
                self.send(403, {"error": "Managed browsers cannot access Desk controls"})
                return
            try:
                if playground is not None and browser_get(self, visual, playground.browser):
                    return
                if playground is not None and apps_get(self, playground.apps):
                    return
                if visual_get(self, visual, public_origin):
                    return
            except (VisualError, BrowserError, ValueError, TypeError, OSError, RuntimeError) as error:
                self.send(getattr(error, 'status', 400), {'error': str(error)})
                return
            if not self.local_request():
                self.send(403, {"error": "Use this playground's loopback URL"})
            elif urlsplit(self.path).path == "/":
                self.send(200, Path(__file__).with_name("index.html").read_bytes(),
                          "text/html; charset=utf-8")
            elif urlsplit(self.path).path == "/workspace" or self.path in WORKSPACE_ASSETS:
                name = 'workspace.html' if urlsplit(self.path).path == '/workspace' else self.path[1:]
                asset = Path(__file__).parent / name
                if asset.is_file():
                    self.send(200, asset.read_bytes(), WORKSPACE_TYPES[asset.suffix])
                else:
                    self.send(404, {"error": "Not found"})
            elif self.path == "/api/jarvis/state":
                state = playground.jarvis.state
                with state.lock:
                    etag = f'"{state.session_id}:{state.revision}"'
                    snapshot = None if self.headers.get('If-None-Match') == etag else state.browser_snapshot()
                self.send(304 if snapshot is None else 200, b'' if snapshot is None else snapshot,
                          headers={'ETag': etag})
            elif urlsplit(self.path).path == "/api/state":
                try:
                    query = parse_qs(urlsplit(self.path).query)
                    if set(query) - {"tab", "pane"} or any(len(v) != 1 for v in query.values()):
                        raise ValueError("Invalid viewing selection")
                    self.send(200, playground.state(query.get("tab", [None])[0], query.get("pane", [None])[0]))
                except Exception as error:
                    self.send(503, {"error": str(error)})
            elif self.path in ("/voice.js", "/readback.js", "/microphone.js", "/terminal.js", "/jarvis.js", "/wake.js", "/device-view.js", "/notifications.js", "/service-worker.js", "/visual-readers.js", "/managed-browser.js"):
                self.send(200, Path(__file__).with_name(self.path[1:]).read_bytes(), "text/javascript")
            elif self.path == "/manifest.json":
                self.send(200, Path(__file__).with_name("manifest.json").read_bytes(), "application/manifest+json")
            elif self.path in ("/icon-192.png", "/icon-512.png"):
                self.send(200, Path(__file__).with_name(self.path[1:]).read_bytes(), "image/png")
            elif self.path in ("/pixel-workspace.js", "/pixel-workspace.css", "/visual-workspace.js", "/visual-workspace.css", "/vendor/marked.min.js", "/vendor/purify.min.js", "/vendor/pdfjs/pdf.mjs", "/vendor/pdfjs/pdf.worker.mjs"):
                asset = Path(__file__).parent / self.path[1:]
                self.send(200, asset.read_bytes(), "text/css" if asset.suffix == '.css' else "text/javascript")
            elif self.path.startswith("/wake-assets/"):
                relative = self.path[len("/wake-assets/"):]
                assets = Path(__file__).with_name("wake-assets")
                allowed = {str(path.relative_to(assets)): path for path in assets.rglob("*") if path.is_file()}
                if relative not in allowed:
                    self.send(404, {"error": "Not found"})
                else:
                    types = {".js": "text/javascript", ".wasm": "application/wasm", ".json": "application/json"}
                    self.send(200, allowed[relative].read_bytes(), types.get(allowed[relative].suffix, "application/octet-stream"))
            elif self.path == "/favicon.ico":
                self.send(204, b"")
            else:
                self.send(404, {"error": "Not found"})

        def do_POST(self):
            if self.headers.get("X-Jev-Managed-Browser") == "1":
                self.send(403, {"error": "Managed browsers cannot access Desk controls"})
                return
            if not self.local_request():
                self.send(403, {"error": "Cross-origin requests are not allowed"})
                return
            try:
                if playground is not None and browser_post(self, visual, playground.browser):
                    return
                if playground is not None and (provider_post(self, playground.providers) or apps_post(self, playground.apps)):
                    return
                if visual_post(self, visual):
                    return
            except (VisualError, BrowserError, ValueError, TypeError, OSError, RuntimeError) as error:
                self.send(getattr(error, 'status', 400), {'error': str(error)})
                return
            if self.path not in ("/api/jarvis/turn", "/api/jarvis/turn-decision", "/api/jarvis/cancel", "/api/jarvis/playback", "/api/request", "/api/select", "/api/input", "/api/speech", "/api/spoken-version", '/api/replies/heard',
                                 "/api/voice-event", "/api/groups/create", "/api/groups/rename",
                                 "/api/tabs/create", "/api/tabs/rename", "/api/tabs/move", "/api/panes/start-agent",
                                 "/api/tabs/close", "/api/panes/close", "/api/scroll", "/api/history", "/api/history/details", "/api/history/file", "/api/agents/settings", "/api/actions",
                                 '/api/task-sessions/issue', '/api/task-sessions/action',
                                 '/api/close/confirm', '/api/close/cancel', '/api/clarification',
                                 '/api/push/state', '/api/push/subscribe', '/api/push/unsubscribe',
                                 '/api/push/test', '/api/push/mute', '/api/push/open'):
                self.send(404, {"error": "Not found"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                limit = 128000 if self.path in ("/api/speech", "/api/request", "/api/jarvis/turn", "/api/jarvis/turn-decision", "/api/spoken-version", "/api/voice-event", "/api/task-sessions/issue") else 8192
                if self.headers.get_content_type() != "application/json" or not 0 < size <= limit:
                    raise ValueError(f"Send a JSON request up to {limit} bytes")
                body = json.loads(self.rfile.read(size))
                if self.path.startswith('/api/push/'):
                    if not isinstance(body, dict) or body.get('session_id') != playground.jarvis.state.session_id:
                        raise PushError('Desk session changed; refresh before changing notifications', 409)
                    allowed = {
                        '/api/push/state': {'session_id', 'device_id', 'target'},
                        '/api/push/subscribe': {'session_id', 'device_id', 'subscription'},
                        '/api/push/unsubscribe': {'session_id', 'device_id'},
                        '/api/push/test': {'session_id', 'device_id', 'target'},
                        '/api/push/mute': {'session_id', 'device_id', 'target', 'muted'},
                        '/api/push/open': {'session_id', 'device_id', 'event_id', 'target', 'status'},
                    }[self.path]
                    if set(body) != allowed and not (self.path == '/api/push/state'
                                                     and set(body) == allowed - {'target'}):
                        raise PushError('Unknown or missing notification request field')
                    if self.path == '/api/push/state':
                        agent = None
                        target = body.get('target')
                        if target is not None:
                            if not isinstance(target, dict):
                                raise PushError('Invalid notification conversation')
                            agent = playground.validate_pane(target.get('tab'), target.get('pane'), target.get('identity'))
                            if not agent.get('agent'):
                                raise PushError('Only agent conversations can be muted')
                        result = playground.push.state(body['device_id'], agent)
                    elif self.path == '/api/push/subscribe':
                        result = playground.push.subscribe(body['device_id'], body['subscription'])
                    elif self.path == '/api/push/unsubscribe':
                        result = playground.push.unsubscribe(body['device_id'])
                    elif self.path == '/api/push/test':
                        target = body['target']
                        if not isinstance(target, dict):
                            raise PushError('Invalid notification conversation')
                        pane = playground.validate_pane(target.get('tab'), target.get('pane'), target.get('identity'))
                        if not pane.get('agent'):
                            raise PushError('Select an agent conversation to test notifications')
                        tab = next((tab for tab in playground.observe()['tabs'] if tab['id'] == target['tab']), None)
                        if tab is None:
                            raise PushError('That tab is no longer available', 409)
                        result = playground.push.test(body['device_id'], target, tab['name'])
                    elif self.path == '/api/push/mute':
                        target = body['target']
                        if not isinstance(target, dict):
                            raise PushError('Invalid notification conversation')
                        pane = playground.validate_pane(target.get('tab'), target.get('pane'), target.get('identity'))
                        if not pane.get('agent'):
                            raise PushError('Only agent conversations can be muted')
                        result = playground.push.mute(body['device_id'], pane, body['muted'])
                    else:
                        result = playground.push.open(body['device_id'], body['event_id'], body['target'],
                                                      body['status'], playground.validate_pane)
                    self.send(200, result)
                    return
                if self.path.startswith('/api/jarvis/'):
                    if not isinstance(body, dict) or body.get('session_id') != playground.jarvis.state.session_id:
                        raise ValueError('Jarvis session changed; refresh before acting')
                    allowed = {'/api/jarvis/turn': {'session_id', 'request_id', 'text', 'source', 'capture_target', 'subject', 'stream', 'client_id', 'transcript_id', 'transcript_revision', 'decision_id', 'explicit_send', 'visual_reference'},
                               '/api/jarvis/turn-decision': {'session_id', 'client_id', 'transcript_id', 'transcript_revision', 'text', 'subject', 'invalidate'},
                               '/api/jarvis/cancel': {'session_id', 'turn_id', 'request_id'},
                               '/api/jarvis/playback': {'session_id', 'op', 'turn_id', 'style', 'playback_id', 'client_id', 'epoch', 'status', 'completed_phrases', 'heard_prefix'}}[self.path]
                    if set(body) - allowed:
                        raise ValueError('Unknown Jarvis request field')
                    if self.path == '/api/jarvis/turn-decision':
                        diagnostic('turn_decision_input', **body)
                        decision = playground.jarvis_turns.decide(body)
                        diagnostic('turn_decision_result', **decision)
                        self.send(200, decision)
                        return
                    if self.path == '/api/jarvis/cancel':
                        if bool(body.get('turn_id')) == bool(body.get('request_id')):
                            raise ValueError('Cancel exactly one captured turn or request ID')
                        turn_id = body.get('turn_id') or playground.jarvis.snapshot()['requests'].get(body['request_id'])
                        self.send(200, (playground.jarvis.cancel(turn_id) if turn_id else None) or {'status': 'not_attempted'})
                        return
                    if self.path == '/api/jarvis/playback':
                        if body.get('op', 'update') == 'create':
                            if set(body) - {'session_id', 'op', 'turn_id', 'client_id', 'epoch', 'style'}:
                                raise ValueError('Unknown playback creation field')
                            result = playground.jarvis_turns.create_playback(body)
                        elif body.get('op', 'update') == 'update':
                            if set(body) - {'session_id', 'op', 'playback_id', 'client_id', 'epoch', 'status', 'completed_phrases', 'heard_prefix'}:
                                raise ValueError('Unknown playback update field')
                            result = playground.jarvis_turns.update_playback(body)
                        else:
                            raise ValueError('Unknown playback operation')
                        diagnostic('playback_ledger', request=body, result=result)
                        self.send(200, result)
                        return
                    diagnostic('http_turn_input', **body)
                    streaming = body.get('stream', False)
                    if type(streaming) is not bool:
                        raise ValueError('stream must be a boolean')
                    if body.get('visual_reference') is not None:
                        playground.providers.stage_reference(body['request_id'], body['visual_reference'])
                    selection = {'subject': playground.jarvis_turns.subject(body)} if 'subject' in body else {}
                    playground.jarvis_turns.commit(body)
                    result = playground.jarvis.submit(body['text'], body['request_id'], capture_target=body.get('capture_target'),
                                                       source=body.get('source', 'typed'), **selection)
                    diagnostic('http_turn_receipt', request_id=body['request_id'], result=result)
                    if streaming:
                        self.start_stream()
                        try:
                            if result['status'] == 'completed' and result['text'] and not result.get('readback'):
                                self.stream_event('text', text=result['text'])
                            self.stream_event('result', result=result)
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                    else:
                        self.send(200, result)
                    return
                if self.path == '/api/spoken-version':
                    diagnostic('rendition_input', request=body)
                    retain = playground.jarvis_turns.tracked_rendition(body)
                    def emit_rendition(text):
                        if retain:
                            retain(text)
                        self.stream_event('text', text=text)
                    if body.get('stream'):
                        self.start_stream()
                        try:
                            result = playground.readbacks.render(body['text'], body.get('mode', 'spoken'),
                                      emit_rendition)
                            if retain:
                                retain(complete=True, full_text=result['text'])
                            diagnostic('rendition_result', request=body, result=result)
                            playground.voice.record('spoken_rendition', original=body['text'], **result)
                            self.stream_event('result', result=result)
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                        except Exception as error:
                            try:
                                self.stream_event('error', error=str(error))
                            except (BrokenPipeError, ConnectionResetError):
                                pass
                    else:
                        result = playground.readbacks.render(body['text'], body.get('mode', 'spoken'), (lambda text: retain(text)) if retain else None)
                        if retain:
                            retain(complete=True, full_text=result['text'])
                        diagnostic('rendition_result', request=body, result=result)
                        playground.voice.record('spoken_rendition', original=body['text'], **result)
                        self.send(200, result)
                    return
                if self.path == "/api/speech":
                    self.send(200, playground.voice.speak(body["text"], body.get('profile', 'current')), "audio/mpeg")
                    return
                if self.path == "/api/voice-event":
                    if body.get("kind") == "pipeline":
                        diagnostic("browser", client=body.get("detail"))
                        self.send(200, {"ok": True})
                        return
                    if body["kind"] not in ("mic_started", "mic_stopped", "playback_started", "playback_ended",
                                             "playback_cancelled", "voice_error", "speech_detected"):
                        raise ValueError("Unknown voice event")
                    playground.voice.record(body["kind"], detail=str(body.get("detail", ""))[:2000])
                    self.send(200, {"ok": True})
                    return
                if self.path == "/api/select":
                    window_id = body["tab"]
                    if not isinstance(window_id, str):
                        raise ValueError("A tab id is required")
                    self.send(200, playground.select_tab(window_id, body.get('pane')))
                    return
                if self.path == '/api/replies/heard':
                    playground.heard_reply(body)
                    self.send(200, {'ok': True})
                    return
                if self.path == "/api/input":
                    self.send(200, playground.terminal_input(
                        body["tab"], text=body.get("text"), key=body.get("key"),
                        pane_id=body['pane'], identity=body['identity']))
                    return
                if self.path == '/api/agents/settings':
                    from agent_launch import resolve_settings
                    if set(body) - {'source', 'overrides'} or 'source' not in body:
                        raise ValueError('An exact source pane is required')
                    self.send(200, resolve_settings(playground, **body))
                    return
                if self.path == '/api/task-sessions/issue':
                    self.send(200, playground.task_sessions.issue(body))
                    return
                if self.path == '/api/task-sessions/action':
                    if not isinstance(body, dict) or set(body) != {'action', 'token'}:
                        raise ValueError('Only a task capability and fixed action are accepted')
                    self.send(200, playground.task_sessions.action(body['token'], body['action']))
                    return
                if self.path == '/api/actions':
                    if set(body) != {'request_id', 'operation', 'target', 'arguments'}:
                        raise ValueError('An exact control request is required')
                    allowed = {'command': {'command'}, 'launch': {'overrides', 'name', 'group_id'},
                               'edit': {'turn_id', 'item_id', 'original_text', 'text'}}
                    operation, arguments = body['operation'], body['arguments']
                    if operation not in allowed or not isinstance(arguments, dict) or set(arguments) - allowed[operation]:
                        raise ValueError('Unsupported control arguments')
                    if not isinstance(body['target'], dict) or set(body['target']) != {'tab', 'pane', 'identity'}:
                        raise ValueError('An exact captured pane is required')
                    self.send(200, playground.workspace_actions.run(**body))
                    return
                if self.path == '/api/history':
                    if set(body) - {'tab', 'pane', 'identity', 'before', 'agent_id'} or not {'tab', 'pane', 'identity'} <= set(body):
                        raise ValueError('An exact conversation is required')
                    self.send(200, playground.conversation_history(**body))
                    return
                if self.path == '/api/history/file':
                    from linked_files import publish_link
                    if set(body) - {'target', 'href', 'turn_id', 'item_id', 'before'} or not {'target', 'href', 'turn_id', 'item_id'} <= set(body):
                        raise ValueError('An exact reply file link is required')
                    self.send(200, publish_link(playground, **body))
                    return
                if self.path == '/api/history/details':
                    required = {'tab', 'pane', 'identity', 'turn_id', 'item_index', 'item_key'}
                    if set(body) - (required | {'before', 'offset'}) or not required <= set(body):
                        raise ValueError('An exact conversation and history item are required')
                    self.send(200, playground.conversation_details(**body))
                    return
                if self.path == '/api/scroll':
                    if set(body) != {'tab', 'pane', 'identity', 'direction'}:
                        raise ValueError('An exact pane and scroll direction are required')
                    diagnostic('terminal_scroll_input', **body)
                    try:
                        result = playground.scroll_terminal(**body)
                    except Exception as error:
                        diagnostic('terminal_scroll_failed', **body, error=str(error))
                        raise
                    diagnostic('terminal_scroll_submitted', **body)
                    self.send(200, result)
                    return
                if self.path == '/api/panes/start-agent':
                    if set(body) != {'tab', 'pane', 'identity', 'provider'}:
                        raise ValueError('An exact shell pane and provider are required')
                    self.send(200, playground.start_agent(body['tab'], body['pane'], body['identity'], body['provider']))
                    return
                if self.path == '/api/panes/close':
                    if not isinstance(body['identity'], str):
                        raise ValueError('A pane identity is required')
                    self.send(200, playground.close_pane(body['tab'], body['pane'], body['identity']))
                    return
                if self.path == '/api/tabs/close':
                    self.send(200, playground.close_tab(body['tab'], body['identities']))
                    return
                if self.path in ('/api/close/confirm', '/api/close/cancel'):
                    self.send(200, playground.confirm_close(body['id'], cancel=self.path.endswith('/cancel')))
                    return
                if self.path == '/api/clarification':
                    self.send(200, playground.resolve_clarification(body['id'], body['choice']))
                    return
                if self.path == "/api/groups/create":
                    self.send(200, playground.create_group(body["name"]))
                    return
                if self.path == "/api/groups/rename":
                    self.send(200, playground.rename_group(body["group"], body["name"]))
                    return
                if self.path == "/api/tabs/create":
                    if set(body) != {'name', 'group', 'source'}:
                        raise ValueError('An exact source pane is required')
                    self.send(200, playground.create_tab(body["name"], body["group"], body['source']))
                    return
                if self.path == "/api/tabs/rename":
                    self.send(200, playground.rename_tab(body["tab"], body["name"]))
                    return
                if self.path == "/api/tabs/move":
                    self.send(200, playground.move_tab(
                        body["tab"], body["group"], body.get("before")))
                    return
                if body.get('visual_reference') is not None:
                    playground.providers.stage_reference(body.get('request_id'), body['visual_reference'])
                request = body["request"]
                if not isinstance(request, str) or not request.strip():
                    raise ValueError("A nonempty request string is required")
            except (PushError, VisualError) as error:
                self.send(error.status, {"error": str(error)})
                return
            except (ValueError, KeyError, TypeError) as error:
                self.send(400, {"error": str(error)})
                return
            except (RuntimeError, OSError) as error:
                self.send(502, {"error": str(error)})
                return
            streaming = body.get('stream', False)
            if streaming:
                self.start_stream()
            try:
                event = playground.submit_literal(request, "voice" if body.get("source") == "voice" else "typed",
                                                  request_id=body.get("request_id"), capture_target=body.get('capture_target'))
            except ValueError as error:
                if streaming:
                    self.stream_event('error', error=str(error))
                else:
                    self.send(400, {'error': str(error)})
                return
            if streaming:
                try:
                    self.stream_event('result', result=event)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            else:
                self.send(200 if event["outcome"] == "ok" else 502, event)

        def log_message(self, *_):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--source-session", default="tabs")
    parser.add_argument("--view-session")
    parser.add_argument("--redact-terminal-logs", action="store_true")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--independent-selection", action="store_true")
    parser.add_argument("--public-origin")
    parser.add_argument("--voice-port", type=int, default=0)
    parser.add_argument("--minecraft-port", type=int)
    args = parser.parse_args()
    if args.public_origin and not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?", args.public_origin):
        parser.error("public-origin must be an exact HTTPS origin")
    load_voice_settings()
    app = Playground(args.socket, args.run_dir / "events.jsonl",
                     source_session=args.source_session, view_session=args.view_session,
                     redact_terminal_logs=args.redact_terminal_logs,
                     independent_selection=args.independent_selection)
    server = make_server(app, args.port, args.public_origin)
    url = f"http://127.0.0.1:{server.server_port}"
    voice_server = app.voice.start(url, port=args.voice_port, public_origin=args.public_origin)
    minecraft = None
    if args.minecraft_port is not None:
        from minecraft_bridge import MinecraftBridge
        minecraft = MinecraftBridge(app, url,
                                    f"ws://127.0.0.1:{voice_server.socket.getsockname()[1]}",
                                    port=args.minecraft_port)
        minecraft_port = minecraft.start()
        (args.run_dir / "minecraft-url").write_text(f"ws://127.0.0.1:{minecraft_port}")
    (args.run_dir / "url").write_text(url)
    print(url, flush=True)
    app.readback_preparation.start(app.readback_agents)
    try:
        server.serve_forever()
    finally:
        if minecraft:
            minecraft.stop()
        voice_server.shutdown()
        app.readback_preparation.stop()
        app.readbacks.pool.shutdown(wait=True, cancel_futures=True)
        app.jarvis_store.close()
        app.workspace_actions.db.close()
