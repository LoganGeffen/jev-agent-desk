"""Deliver proactive nudges to a Claude orchestrator through its prompt hook.

An interactive Claude session has no queue a background service can submit to
without typing into its pane, so a nudge rides along with the next prompt Logan
sends in the configured central session. Delivery means the nudge was emitted
in hook output; whether it is surfaced stays the model's judgment.
"""
import json
from pathlib import Path
import time

from .proactive import ProactiveStore, current_mandates, current_sources
from .proactive_delivery import input_for
from .proactive_service import nudge_valid

ABANDONED_SECONDS = 120


def central_session(profile):
    command = profile.get('command_context') or {}
    return json.loads(Path(command['config']).read_text()).get('thread_id') if command.get('config') else None


def claim(profile, payload):
    """Return (nudge, store) for an eligible nudge, or None. The caller settles it."""
    integration = profile.get('proactive')
    if not integration or payload.get('hook_event_name') != 'UserPromptSubmit' or payload.get('agent_id'):
        return None
    if central_session(profile) != 'desk:claude:' + str(payload.get('session_id')):
        return None
    config = json.loads(Path(integration['config']).read_text())
    store = ProactiveStore(config['db'])
    try:
        with store.connection:
            store.connection.execute("""UPDATE nudges SET status='uncertain',settled_at=?,
                outcome_note='Hook ended before settling Claude delivery; no automatic retry'
                WHERE status='delivering' AND attempted_at<?""", (time.time(), time.time() - ABANDONED_SECONDS))
        nudge = store.claim(mandates=current_mandates(config), sources=current_sources(config),
            timezone_name=config.get('timezone', 'America/New_York'), quiet_start=config.get('quiet_start', 22),
            quiet_end=config.get('quiet_end', 8), cooldown_seconds=config.get('cooldown_seconds', 3600))
        if not nudge:
            store.close()
            return None
        if not nudge_valid(config, nudge):
            store.settle(nudge['id'], 'failed', note='Candidate expired, changed, or its sources were unhealthy before Claude delivery')
            store.close()
            return None
        return nudge, store
    except BaseException:
        store.close()
        raise


def context_text(nudge):
    return input_for(nudge)[0]['text']
