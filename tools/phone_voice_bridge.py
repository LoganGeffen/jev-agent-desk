#!/usr/bin/python3
"""Use a phone browser as the media endpoint of native Codex CLI voice.

Codex on the laptop keeps the thread, credentials and realtime signalling. The phone page answers the
same framed voice-host protocol as the Windows bridge and owns only WebRTC microphone/speaker media.
`helper` runs under Codex's filtered environment and uses only the standard library.
"""
from __future__ import annotations

import argparse
import asyncio
import hmac
import fcntl
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys

MAX_FRAME = 131072
ROOT = Path(__file__).resolve().parent.parent
ENDPOINT_FILE = Path.home() / '.local/state/jev-voice-switch/media-endpoint.json'
PAGES = {'/phone': ('phone-voice.html', 'text/html; charset=utf-8'),
         '/phone-voice.js': ('phone-voice.js', 'text/javascript; charset=utf-8')}
REQUEST_TIMEOUT = 30


def _exact(stream, count: int) -> bytes:
    data = bytearray()
    while len(data) < count:
        part = stream.read(count - len(data)) if hasattr(stream, 'read') else stream.recv(count - len(data))
        if not part:
            if data:
                raise EOFError
            return b''
        data += part
    return bytes(data)


def read_frame(stream) -> dict | None:
    header = _exact(stream, 4)
    if not header:
        return None
    length = struct.unpack('>I', header)[0]
    if not 0 < length <= MAX_FRAME:
        raise ValueError('invalid voice frame length')
    body = _exact(stream, length)
    if len(body) != length:
        raise EOFError
    message = json.loads(body)
    if not isinstance(message, dict):
        raise ValueError('invalid voice frame')
    return message


def encode(message: dict) -> bytes:
    body = json.dumps(message, separators=(',', ':')).encode()
    return struct.pack('>I', len(body)) + body


def helper(socket_path: Path) -> int:
    """Codex voice-host stand-in: forward each request frame to the relay and its reply back."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as relay:
        relay.connect(str(socket_path))
        while True:
            request = read_frame(sys.stdin.buffer)
            if request is None:
                return 0
            relay.sendall(encode(request))
            response = read_frame(relay)
            if response is None or response.get('type') == 'error':
                # The phone is gone or failed; Codex stops this voice session and nothing is replayed.
                return 24
            sys.stdout.buffer.write(encode(response))
            sys.stdout.buffer.flush()


class Relay:
    def __init__(self, token: str):
        self.token = token
        self.phone = None
        self.session = 0
        self.helper_active = False
        self.pending: asyncio.Future | None = None
        self.request_id = 0
        self.pending_id = None

    async def phone_connection(self, websocket) -> None:
        try:
            first = json.loads(await asyncio.wait_for(websocket.recv(), 5))
        except Exception:
            await websocket.close(4400, 'authentication required')
            return
        if (not isinstance(first, dict) or first.get('type') != 'auth' or not isinstance(first.get('token'), str)
                or not hmac.compare_digest(first['token'].encode(), self.token.encode())):
            await websocket.close(4401, 'unauthorized')
            return
        if self.phone is not None:
            await websocket.close(4409, 'another phone is attached')
            return
        self.phone = websocket
        try:
            await websocket.send(json.dumps({'type': 'attached'}))
            async for raw in websocket:
                message = json.loads(raw)
                # Replies for an ended or different session are dropped: late media answers never apply.
                if (isinstance(message, dict) and message.get('session') == self.session
                        and message.get('requestId') == self.pending_id
                        and self.helper_active and self.pending and not self.pending.done()
                        and isinstance(message.get('response'), dict)):
                    self.pending.set_result(message['response'])
        except Exception:
            pass
        finally:
            self.phone = None
            if self.pending and not self.pending.done():
                self.pending.set_exception(ConnectionError('phone disconnected'))

    async def helper_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.helper_active or self.phone is None:
            writer.close()
            return
        self.helper_active = True
        self.session += 1
        session, phone = self.session, self.phone
        try:
            while True:
                header = await reader.readexactly(4)
                length = struct.unpack('>I', header)[0]
                if not 0 < length <= MAX_FRAME:
                    break
                request = json.loads(await reader.readexactly(length))
                self.pending = asyncio.get_running_loop().create_future()
                self.request_id += 1
                self.pending_id = self.request_id
                await phone.send(json.dumps({'session': session, 'requestId': self.pending_id, 'request': request}))
                response = await asyncio.wait_for(self.pending, REQUEST_TIMEOUT)
                writer.write(encode(response))
                await writer.drain()
        except Exception:
            pass
        finally:
            if self.pending is not None:
                if self.pending.done() and not self.pending.cancelled():
                    self.pending.exception()
                elif not self.pending.done():
                    self.pending.cancel()
            self.pending = None
            self.pending_id = None
            self.helper_active = False
            if self.phone is phone:
                try:
                    self.request_id += 1
                    await phone.send(json.dumps({'session': session, 'requestId': self.request_id, 'request': {'type': 'close'}}))
                except Exception:
                    pass
            writer.close()


async def serve(port: int, token: str, socket_path: Path, ready=None) -> None:
    from websockets.asyncio.server import serve as websocket_serve
    from websockets.datastructures import Headers
    from websockets.http11 import Response

    relay = Relay(token)

    def request(connection, http_request):
        if http_request.path == '/ws':
            return None
        page = PAGES.get(http_request.path.split('?', 1)[0])
        if not page:
            return Response(404, 'Not Found', Headers([('Content-Length', '0')]), b'')
        body = (ROOT / page[0]).read_bytes()
        return Response(200, 'OK', Headers([
            ('Content-Type', page[1]), ('Content-Length', str(len(body))), ('Cache-Control', 'no-store'),
            ('Permissions-Policy', 'microphone=(self)'),
        ]), body)

    socket_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(socket_path.parent, 0o700)
    lock_path = socket_path.with_name(socket_path.name + '.lock')
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('phone relay already owns socket') from error
        if socket_path.exists():
            socket_path.unlink()
        unix = await asyncio.start_unix_server(relay.helper_connection, path=str(socket_path))
        os.chmod(socket_path, 0o600)
        try:
            async with websocket_serve(relay.phone_connection, '127.0.0.1', port, process_request=request,
                                       max_size=MAX_FRAME * 2) as server:
                if ready:
                    ready(server.sockets[0].getsockname()[1], relay)
                async with unix:
                    await asyncio.Future()
        finally:
            unix.close()
            await unix.wait_closed()
            socket_path.unlink(missing_ok=True)
    finally:
        os.close(descriptor)


def select(endpoint: str, socket_path: Path | None) -> dict:
    """Choose the media endpoint for the next voice start; an active call is never moved."""
    ENDPOINT_FILE.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(ENDPOINT_FILE.parent, 0o700)
    if endpoint == 'laptop':
        ENDPOINT_FILE.unlink(missing_ok=True)
        return {'endpoint': 'laptop'}
    value = {'helper': str(Path(__file__).resolve()), 'arguments': ['helper', '--socket', str(socket_path)]}
    temporary = ENDPOINT_FILE.with_suffix('.tmp')
    temporary.write_text(json.dumps(value))
    os.chmod(temporary, 0o600)
    temporary.replace(ENDPOINT_FILE)
    return {'endpoint': 'phone', **value}


def load_token(path: Path) -> str:
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError('token file must be owner-only')
    token = path.read_text().strip()
    if len(token) < 32:
        raise ValueError('token must be at least 32 characters')
    return token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='phone_voice_bridge.py')
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('serve')
    run.add_argument('--port', type=int, required=True)
    run.add_argument('--token-file', type=Path, required=True)
    run.add_argument('--socket', type=Path, required=True)
    forward = commands.add_parser('helper')
    forward.add_argument('--socket', type=Path, required=True)
    choose = commands.add_parser('select')
    choose.add_argument('endpoint', choices=('phone', 'laptop'))
    choose.add_argument('--socket', type=Path)
    arguments = parser.parse_args(argv)
    if arguments.command == 'helper':
        try:
            return helper(arguments.socket)
        except (OSError, ValueError, EOFError) as error:
            print('Codex phone voice: ' + type(error).__name__, file=sys.stderr)
            return 24
    if arguments.command == 'select':
        if arguments.endpoint == 'phone' and not arguments.socket:
            parser.error('select phone requires --socket')
        print(json.dumps(select(arguments.endpoint, arguments.socket)))
        return 0
    asyncio.run(serve(arguments.port, load_token(arguments.token_file), arguments.socket))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
