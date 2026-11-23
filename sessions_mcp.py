"""Private stdio session controls for Logan's local Codex orchestrator."""
import argparse
import json
from pathlib import Path
import sys

from live_connection import resolve as resolve_caller
from voice_mcp import DeskError, VoiceConnector, from_config, handle


class SessionConnector(VoiceConnector):
    live_dir = Path('~/.local/state/jev-agent-desk/jarvis').expanduser()

    def instructions(self):
        return ('The configured local Codex orchestrator owns delegation. Use short, self-contained briefs '
                'for authorized sessions. Start defaults to Codex. A delivery receipt confirms submission. '
                'Read status, history or updates to verify the outcome. Only interrupt or close when Logan authorizes it.')

    def resolve(self, query, conversation=False):
        target, state = super().resolve(query, conversation)
        if query == getattr(self, 'pinned_identity', None) and target['identity'] != query:
            raise DeskError('The target session identity changed.')
        return target, state

    def authorize(self, name, args, metadata):
        provider, thread = self.orchestrator_conversation()
        if provider != 'codex' or not isinstance(metadata, dict) or metadata.get('threadId') != thread:
            raise DeskError('Only the configured native Codex orchestrator can change sessions.')
        try:
            caller = resolve_caller(self.live_dir, metadata)
        except (OSError, ValueError, KeyError) as error:
            raise DeskError('Could not verify the local orchestrator connection.') from error
        owner = self.orchestrator(self.sessions()[0])
        if (owner['thread_id'] != thread or caller.record['tab'] != owner['tab']
                or caller.record['pane'] != owner['pane']):
            raise DeskError('The configured orchestrator changed. Check its current identity.')
        if name == 'start_session':
            self.issuer = owner
            return {**args, 'provider': args.get('provider') or 'codex'}
        target, _ = self.resolve(args.get('session'), conversation=name == 'send_to_session')
        if target['tab'] == owner['tab'] and (name == 'close_session' or target['pane'] == owner['pane']):
            raise DeskError('The local orchestrator cannot target its own session.')
        self.pinned_identity = target['identity']
        return {**args, 'session': target['identity']}

    def launch_source(self, rows):
        owner = self.orchestrator(rows)
        if owner['identity'] != self.issuer['identity']:
            raise DeskError('The orchestrator identity changed before launch.')
        return owner


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path('~/.config/jev-voice/config.json').expanduser())
    args = parser.parse_args()
    connector = from_config(json.loads(args.config.read_text()), SessionConnector)
    for line in sys.stdin:
        identifier = None
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError('Invalid request')
            identifier = message.get('id')
            metadata = (message.get('params') or {}).get('_meta') or {}
            caller = metadata.get('threadId') or 'local-codex'
            response = handle(connector, caller, message, local=True)
        except (ValueError, TypeError, AttributeError):
            response = {'jsonrpc': '2.0', 'id': identifier, 'error': {'code': -32600, 'message': 'Invalid request'}}
        except Exception:
            response = {'jsonrpc': '2.0', 'id': identifier, 'error': {'code': -32603, 'message': 'Session service failed'}}
        if response is not None:
            print(json.dumps(response), flush=True)


if __name__ == '__main__':
    main()
