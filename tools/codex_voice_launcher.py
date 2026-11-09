#!/usr/bin/python3
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import sys


WINDOWS_HELPER = '/mnt/c/Users/logan/AppData/Local/CodexVoiceBridge/browser-runtime-0.167.0/VoicePushToTalk.exe'
TELEMETRY_SOCKET = Path.home() / '.local/state/jev-voice-switch/telemetry.sock'
MAX_FRAME = 131072


def valid_interop_socket(value):
    try:
        path = Path(value).resolve(strict=True)
        info = path.stat()
        return path.parent == Path('/run/WSL') and info.st_uid == 0 and stat.S_ISSOCK(info.st_mode)
    except (OSError, ValueError, TypeError):
        return False


def repair_interop_environment():
    if not valid_interop_socket(os.environ.get('WSL_INTEROP')):
        os.environ.pop('WSL_INTEROP', None)
    pid = os.getpid()
    while not os.environ.get('WSL_INTEROP'):
        process = Path('/proc') / str(pid)
        try:
            if process.stat().st_uid == os.getuid():
                for entry in (process / 'environ').read_bytes().split(b'\0'):
                    if entry.startswith(b'WSL_INTEROP='):
                        candidate = os.fsdecode(entry.split(b'=', 1)[1])
                        if valid_interop_socket(candidate):
                            os.environ['WSL_INTEROP'] = candidate
                            break
            parent = int(next(line.split()[1] for line in (process / 'status').read_text().splitlines()
                              if line.startswith('PPid:')))
            if parent <= 1:
                break
            pid = parent
        except (OSError, ValueError, StopIteration):
            break
    if not os.environ.get('WSL_INTEROP') and valid_interop_socket('/run/WSL/1_interop'):
        os.environ['WSL_INTEROP'] = '/run/WSL/1_interop'
    if not os.environ.get('WSL_INTEROP'):
        raise RuntimeError('WSL interoperability socket is unavailable')


def read_frame(stream):
    header = stream.read(4)
    if not header:
        return None
    if len(header) != 4:
        raise EOFError
    length = struct.unpack('>I', header)[0]
    if not 0 < length <= MAX_FRAME:
        raise ValueError('invalid voice frame length')
    body = stream.read(length)
    if len(body) != length:
        raise EOFError
    message = json.loads(body)
    if not isinstance(message, dict):
        raise ValueError('invalid voice frame')
    return header + body, message


def emit(event, telemetry_socket=TELEMETRY_SOCKET):
    try:
        info = telemetry_socket.stat()
        parent = telemetry_socket.parent.stat()
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
                or parent.st_uid != os.getuid() or parent.st_mode & 0o077):
            return
        started = (Path('/proc') / str(os.getpid()) / 'stat').read_text().rsplit(')', 1)[1].split()[19]
        payload = json.dumps({'event': event, 'pid': os.getpid(), 'started': started},
                             separators=(',', ':')).encode()
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
            client.sendto(payload, str(telemetry_socket))
    except OSError:
        pass


def proxy(helper, arguments, input_stream=None, output_stream=None, telemetry_socket=TELEMETRY_SOCKET):
    input_stream = input_stream or sys.stdin.buffer
    output_stream = output_stream or sys.stdout.buffer
    process = subprocess.Popen(
        [helper, *arguments], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    transport_ready = False
    devices_opened = False
    controls_applied = False
    ready_emitted = False
    try:
        while True:
            incoming = read_frame(input_stream)
            if incoming is None:
                break
            frame, _request = incoming
            process.stdin.write(frame)
            process.stdin.flush()
            outgoing = read_frame(process.stdout)
            if outgoing is None:
                raise EOFError
            frame, response = outgoing
            output_stream.write(frame)
            output_stream.flush()
            if response.get('type') == 'transportReady':
                transport_ready = True
            elif response.get('type') == 'devicesOpened':
                devices_opened = True
            elif response.get('type') == 'audioControlsApplied':
                controls_applied = True
            elif response.get('type') == 'closed':
                emit('closed', telemetry_socket)
            if transport_ready and devices_opened and controls_applied and not ready_emitted:
                emit('ready', telemetry_socket)
                ready_emitted = True
        process.stdin.close()
        return process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if not process.stdin.closed:
            process.stdin.close()
        process.stdout.close()


def main():
    try:
        repair_interop_environment()
        return proxy(os.environ.get('CODEX_VOICE_WINDOWS_HELPER', WINDOWS_HELPER), sys.argv[1:])
    except (EOFError, ValueError, RuntimeError, OSError) as error:
        print('Codex Windows voice: ' + str(error), file=sys.stderr)
        return 23


if __name__ == '__main__':
    raise SystemExit(main())
