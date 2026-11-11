from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time
import xml.etree.ElementTree as ET

from .session_sources import validate_codex
from .sources import SourceCoverageError
from .voice_switch_types import SwitchRefused


def _normalized(text):
    return ' '.join(text.split())


class NativeVoiceIntent:
    def __init__(self, driver, settle_seconds=1.0):
        self.driver = driver
        self.settle_seconds = settle_seconds

    def read(self, target):
        try:
            self.driver.validate(target)
            home = Path(target.codex_home)
            database = max(home.glob('state_*.sqlite'), key=lambda p: int(p.stem.split('_')[-1]))
            with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=.2)) as db:
                row = db.execute('SELECT rollout_path FROM threads WHERE id=?', (target.thread_id,)).fetchone()
            if not row:
                raise ValueError('missing rollout')
            path = Path(row[0])
            validate_codex(path, target.thread_id)
            backing = spoken = invocation = None
            with path.open('rb') as stream:
                stream.seek(max(0, path.stat().st_size - 1024 * 1024))
                if stream.tell():
                    stream.readline()
                for line in stream:
                    if not line.endswith(b'\n'):
                        break
                    record = json.loads(line)
                    item = record.get('payload', {})
                    if record.get('type') == 'realtime_item':
                        if item.get('type') == 'realtime_session_started':
                            spoken = None
                        elif item.get('type') == 'transcript_segment' and item.get('role') == 'user':
                            spoken = (record.get('ordinal', item.get('id')), _normalized(item['text']))
                    if record.get('type') == 'response_item' and item.get('type') in ('function_call', 'custom_tool_call'):
                        invocation = (record.get('ordinal'), item.get('internal_chat_message_metadata_passthrough', {}).get('turn_id'))
                    if (record.get('type') == 'response_item' and item.get('type') == 'message'
                            and item.get('role') == 'user'):
                        text = '\n'.join(c.get('text', '') for c in item.get('content', [])
                                         if c.get('type') == 'input_text').strip()
                        voice = text.startswith('<realtime_delegation>')
                        if voice:
                            text = ET.fromstring(text).findtext('input', '').strip()
                        if text:
                            backing = (record.get('ordinal', item.get('id')), _normalized(text), voice,
                                       item.get('internal_chat_message_metadata_passthrough', {}).get('turn_id'))
            self.driver.validate(target)
            if backing is None:
                raise ValueError('missing original input')
            return backing, spoken, invocation
        except SwitchRefused:
            raise
        except (OSError, ValueError, sqlite3.Error, ET.ParseError, KeyError, SourceCoverageError):
            raise SwitchRefused('intent_unavailable', 'Current original user input could not be verified; voice was not moved.') from None

    def prepare(self, source):
        before = self.read(source)
        # Keep the source microphone available while a trailing correction is finalized.
        time.sleep(self.settle_seconds)
        after = self.read(source)
        backing, spoken, invocation = after
        if (not invocation or not invocation[1] or backing[3] != invocation[1]
                or not isinstance(backing[0], int) or not isinstance(invocation[0], int)
                or backing[0] > invocation[0]):
            raise SwitchRefused('switch_superseded', 'The tool invocation does not belong to the latest original request; voice was not moved.')
        if before[0] != backing:
            raise SwitchRefused('switch_superseded', 'A newer user request arrived; voice was not moved.')
        if backing[2]:
            if spoken is None or spoken[1] != backing[1]:
                raise SwitchRefused('switch_superseded', 'The latest speech does not match the pending request; voice was not moved.')
            if before[1] != spoken and before[1] is not None and before[1][1] == backing[1]:
                raise SwitchRefused('switch_superseded', 'Newer speech arrived; voice was not moved.')
        elif before != after or (spoken is not None and spoken[0] > backing[0]):
            raise SwitchRefused('switch_superseded', 'Newer speech arrived; voice was not moved.')
        return after

    def check(self, source, captured):
        if self.read(source) != captured:
            raise SwitchRefused('switch_superseded', 'Newer user input superseded the pending switch.')
