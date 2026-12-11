"""Read-only Slack MCP (stdio) for Claude sessions, using the monitors' own Slack user token.

The claude.ai Slack connector keeps losing its authorization; this reads through the same
first-party token the work monitor already relies on, so it does not depend on claude.ai.
"""
import json
import sys

from .direct_connectors import DirectConnectors

LIMIT = 60_000
TOOLS = {
    'slack_search': ('slack.slack_search_public_and_private',
                     'Search Slack messages Logan can see (public, private, DMs). Slack search syntax works in query, '
                     'e.g. "from:@kevelin in:#lit-review after:2026-11-15".',
                     {'query': {'type': 'string'}, 'limit': {'type': 'integer'}, 'cursor': {'type': 'string'}},
                     ['query']),
    'slack_read_channel': ('slack.slack_read_channel',
                           'Read recent messages in a channel or DM by channel id (e.g. C095GDGAQUC).',
                           {'channel_id': {'type': 'string'}, 'limit': {'type': 'integer'},
                            'oldest': {'type': 'string'}, 'latest': {'type': 'string'}, 'cursor': {'type': 'string'}},
                           ['channel_id']),
    'slack_read_thread': ('slack.slack_read_thread',
                          'Read a thread: channel id plus the parent message ts.',
                          {'channel_id': {'type': 'string'}, 'message_ts': {'type': 'string'},
                           'limit': {'type': 'integer'}, 'cursor': {'type': 'string'}},
                          ['channel_id', 'message_ts']),
}


def call(connectors, name, arguments):
    tool = TOOLS[name][0]
    if name == 'slack_search':
        arguments = {'filters': arguments['query'], **{k: arguments[k] for k in ('limit', 'cursor') if k in arguments}}
    data = connectors.read(tool, arguments)
    text = json.dumps(data, ensure_ascii=False)
    return text if len(text) <= LIMIT else text[:LIMIT] + '\n[truncated; narrow the query or page with cursor]'


def handle(connectors, message):
    method, ident = message.get('method'), message.get('id')
    if method == 'initialize':
        result = {'protocolVersion': message.get('params', {}).get('protocolVersion', '2025-06-18'),
                  'capabilities': {'tools': {}}, 'serverInfo': {'name': 'jev-slack', 'version': '1'}}
    elif method == 'tools/list':
        result = {'tools': [{'name': name, 'description': desc,
                             'inputSchema': {'type': 'object', 'properties': props, 'required': required},
                             'annotations': {'readOnlyHint': True}}
                            for name, (_, desc, props, required) in TOOLS.items()]}
    elif method == 'tools/call':
        params = message.get('params', {})
        name, arguments = params.get('name'), params.get('arguments') or {}
        if name not in TOOLS:
            return {'jsonrpc': '2.0', 'id': ident, 'error': {'code': -32602, 'message': 'unknown tool'}}
        try:
            result = {'content': [{'type': 'text', 'text': call(connectors, name, arguments)}]}
        except Exception as error:
            result = {'content': [{'type': 'text', 'text': f'Slack read failed: {error}'}], 'isError': True}
    elif method == 'ping':
        result = {}
    elif ident is None:
        return None
    else:
        return {'jsonrpc': '2.0', 'id': ident, 'error': {'code': -32601, 'message': 'method not found'}}
    return {'jsonrpc': '2.0', 'id': ident, 'result': result}


def main():
    connectors = DirectConnectors()
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        reply = handle(connectors, message)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + '\n')
            sys.stdout.flush()


if __name__ == '__main__':
    main()
