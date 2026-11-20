import json
import os
import re
from pathlib import Path
import shlex
import sqlite3
import subprocess
import time
import sys
import uuid

from codex_actions import tmux
from pane_identity import thread_metadata
from model_stream import ModelConnection


FIELDS = ('provider', 'model', 'effort', 'cwd')
OPTIONAL = ('permission_mode',)
PERMISSION_MODES = ('auto', 'bypassPermissions')


def source_settings(pane):
    settings = {'provider': pane.get('provider'), 'cwd': pane.get('workspace')}
    if pane.get('provider') == 'codex' and pane.get('thread_id'):
        home = Path(os.environ.get('CODEX_HOME', '~/.codex')).expanduser()
        try:
            metadata = thread_metadata(home, {pane['thread_id']}).get(pane['thread_id'], {})
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            metadata = {}
        settings.update(model=metadata.get('model'), effort=metadata.get('reasoning_effort'))
    return settings


def provider_models(provider):
    if provider == 'claude':
        help_text = subprocess.run(['claude', '--help'], capture_output=True, text=True,
                                   check=True, timeout=10).stdout
        model_help = re.search(r'  --model .*?(?=\n  -)', help_text, re.S)
        effort_help = re.search(r'  --effort .*?(?=\n  -)', help_text, re.S)
        if not model_help or not effort_help:
            raise RuntimeError('Installed Claude does not describe model and effort settings')
        aliases = re.findall(r"'([a-z][a-z0-9-]*)'", model_help[0])
        efforts = re.search(r'\(([^)]+)\)', effort_help[0])
        if not aliases or not efforts:
            raise RuntimeError('Installed Claude settings are not recognizable')
        return [{'model': name, 'names': [name], 'efforts': efforts[1].split(', ')} for name in aliases]
    client = ModelConnection()
    try:
        models, cursors = [], set()
        cursor = None
        while True:
            page = client.call('model/list', {'includeHidden': True, 'limit': 100, 'cursor': cursor})
            models.extend({'model': row['model'], 'names': [row['id'], row['model'], row['displayName']],
                           'efforts': [effort['reasoningEffort'] for effort in row['supportedReasoningEfforts']]}
                          for row in page['data'])
            cursor = page.get('nextCursor')
            if not cursor:
                return models
            if cursor in cursors:
                raise RuntimeError('Provider model pagination did not advance')
            cursors.add(cursor)
    finally:
        client.close()


def validate_model_settings(settings):
    if not settings['provider'] or not settings['model']:
        return {}
    try:
        models = provider_models(settings['provider'])
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
        return {'model': 'The installed provider model catalog is unavailable; settings were not guessed'}
    matches = [model for model in models if settings['model'].casefold() in
               {name.casefold() for name in model['names']}]
    if len(matches) != 1:
        return {'model': 'Unknown or ambiguous model. Use an exact supported name: ' +
                ', '.join(model['model'] for model in models)}
    model = matches[0]
    settings['model'] = model['model']
    if settings['effort']:
        if settings['effort'].casefold() not in model['efforts']:
            return {'effort': 'Unsupported effort for ' + model['model'] + '. Use: ' + ', '.join(model['efforts'])}
        settings['effort'] = settings['effort'].casefold()
    return {}


def validate_source(playground, source):
    if not isinstance(source, dict) or set(source) != {'tab', 'pane', 'identity'}:
        raise ValueError('An exact source pane is required')
    if not all(isinstance(value, str) and value for value in source.values()):
        raise ValueError('An exact source pane is required')
    return playground.validate_pane(source['tab'], source['pane'], source['identity'])


def resolve_settings(playground, source, overrides=None):
    overrides = {} if overrides is None else overrides
    if not isinstance(overrides, dict) or set(overrides) - set(FIELDS) - set(OPTIONAL):
        raise ValueError('Launch settings are provider, model, effort and cwd, plus an optional Claude permission_mode')
    for key, value in overrides.items():
        if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
            raise ValueError(f'Launch {key} must be nonempty text')
    pane = validate_source(playground, source)
    inherited = source_settings(pane)
    provider = overrides.get('provider', inherited.get('provider'))
    if provider is not None and provider not in ('codex', 'claude'):
        raise ValueError('Choose Codex or Claude')
    if provider != inherited.get('provider'):
        inherited.pop('model', None)
        inherited.pop('effort', None)
    settings = {key: overrides.get(key, inherited.get(key)) for key in FIELDS}
    if 'permission_mode' in overrides:
        if provider != 'claude' or overrides['permission_mode'] not in PERMISSION_MODES:
            raise ValueError('permission_mode applies to Claude only: ' + ', '.join(PERMISSION_MODES))
        settings['permission_mode'] = overrides['permission_mode']
    if settings['cwd'] and (not Path(settings['cwd']).is_absolute() or not Path(settings['cwd']).is_dir()):
        raise ValueError('Launch cwd must be an existing absolute directory')
    invalid = validate_model_settings(settings)
    validate_source(playground, source)
    missing = [key for key in FIELDS if not settings[key] or key in invalid]
    return {'status': 'missing_settings' if missing else 'ready', 'settings': settings,
            'missing': missing, 'invalid_settings': invalid, 'source': dict(source)}


def provider_command(settings, socket, run_dir, prompt=None):
    if settings['provider'] not in ('codex', 'claude'):
        raise ValueError('Choose Codex or Claude')
    argv = [sys.executable, str(Path(__file__).with_name('managed_session.py')), '--worker', '--inherit-settings',
            '--socket', socket, '--run-dir', str(run_dir), '--session-id', uuid.uuid4().hex,
            '--provider', settings['provider'], '--workspace', settings['cwd'],
            '--model', settings['model'], '--effort', settings['effort']]
    if settings.get('permission_mode'):
        argv += ['--permission-mode', settings['permission_mode']]
    if prompt is not None:
        argv += ['--prompt=' + prompt]
    return argv


def launch_agent(playground, source, overrides=None, name=None, group_id=None, timeout=15, *, focus=True, prompt=None):
    with playground.input_lock:
        result = resolve_settings(playground, source, overrides)
        if result['missing']:
            return {**result, 'ok': False, 'status': 'blocked', 'missing_settings': result['missing'],
                    'attempted': False, 'retryable': False,
                    'error': '; '.join(result['invalid_settings'].values()) or 'Missing launch settings: ' + ', '.join(result['missing'])}
        settings = result['settings']
        name = name or settings['provider'].title()
        if not isinstance(name, str) or not name.strip() or len(name) > 80 or any(ord(c) < 32 for c in name):
            raise ValueError('Choose a tab name of 1 to 80 visible characters')
        before = playground.observe()
        known_threads = {pane.get('thread_id') for tab in before['tabs'] for pane in tab['panes']}
        if group_id is not None and group_id not in {group['id'] for group in before['groups']}:
            raise ValueError('That tab group is no longer available')
        argv = provider_command(settings, playground.socket, playground.log.parent, prompt) if prompt is not None else provider_command(settings, playground.socket, playground.log.parent)
        validate_source(playground, source)
        result.update(ok=False, status='uncertain', attempted=True, retryable=False)
        try:
            created = tmux(playground.socket, 'new-window', '-d', '-P', '-F', '#{window_id}\t#{pane_id}',
                           '-t', playground.source_session + ':', '-n', name, '-c', settings['cwd'],
                           'exec ' + shlex.join(argv))
            tab, pane_id = created.split('\t')
            result.update(tab=tab, pane=pane_id)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            result['error'] = f'Launch outcome could not be confirmed: {error}'
            return result
    deadline = time.monotonic() + timeout
    while True:
        try:
            current = playground.observe()
            tab_state = next((item for item in current['tabs'] if item['id'] == tab), None)
            pane = next((item for item in (tab_state or {}).get('panes', []) if item['id'] == pane_id), None)
            if pane is None:
                result.update(status='failed', error='The new agent exited before its conversation was observed')
                return result
            if pane.get('agent') and pane.get('provider') == settings['provider'] and pane.get('thread_id'):
                if pane['thread_id'] in known_threads:
                    result['error'] = 'The new pane resolved to an existing conversation; launch is unconfirmed'
                    return result
                playground.validate_pane(tab, pane_id, pane['identity'])
                result.update(ok=True, status='completed', identity=pane['identity'], thread_id=pane['thread_id'])
                if group_id is not None:
                    playground.groups.move(tab, group_id, None, current['tabs'])
                if focus:
                    playground.focus(tab, pane_id)
                return result
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            result.update(ok=False, status='uncertain', error=f'Launch observation failed: {error}')
            return result
        if time.monotonic() >= deadline:
            result['error'] = 'The new tab exists, but its conversation identity is not yet confirmed'
            return result
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
