#!/usr/bin/env python3
"""Local Edge media adapter diagnostic; not the official Codex helper."""
import asyncio
from datetime import datetime, timezone
import base64
import subprocess
from collections import deque
import math
import time
import io
import json
import os
from pathlib import Path
import secrets
import struct
import sys

DIAGNOSTICS_PATH = Path(__file__).with_name('voice-diagnostics.jsonl')

COMMIT = '086ccc833bc9cf01024ad2dd6af7dbd421b6bf9a'
PAGE = r'''<!doctype html><meta charset="utf-8"><title>Local voice media</title><body>
<script>
window.voice = (() => {
  let peer, channel, input, output, context, incoming, inputMeter, outputMeter;
  let muted = true, suppressed = true, closed = false, failure, answered = false;
  const history = [];
  let firstFailure, firstError;
  function note(event, reason, error) {
    const entry = {time_ms: Date.now(), event, reason,
      peer: peer?.connectionState, ice: peer?.iceConnectionState,
      channel: channel?.readyState, requested_close: closed,
      error_detail: error?.errorDetail, sctp_cause: error?.sctpCauseCode};
    history.push(entry);
    if (history.length > 32) history.shift();
    return entry;
  }
  function fail(reason) {
    if (!failure) { failure = reason; firstFailure = note('failure', reason); }
  }
  function lifecycle() { return {events: history.slice(), first_failure: firstFailure, first_error: firstError}; }
  let readyResolve, readyReject;
  const ready = new Promise((resolve, reject) => { readyResolve=resolve; readyReject=reject; });
  ready.catch(() => {});
  const audio = new Audio();
  audio.autoplay = true;
  audio.muted = true;
  audio.playsInline = true;
  document.body.appendChild(audio);
  function check() { if (failure) throw new Error(failure); }
  async function devices(kind) {
    const all = await navigator.mediaDevices.enumerateDevices();
    const type = kind === 'input' ? 'audioinput' : 'audiooutput';
    const seen = new Set();
    return all.filter(d => d.kind === type && d.deviceId !== 'communications')
      .map(d => ({id:d.deviceId, name:d.label || (d.deviceId === 'default' ? 'Default' : ''),
                  channels:1, isDefault:d.deviceId === 'default'}))
      .filter(d => d.name && !seen.has(d.id) && seen.add(d.id));
  }
  function meter(stream) {
    const source = context.createMediaStreamSource(stream);
    const analyser = context.createAnalyser();
    analyser.fftSize = 512;
    source.connect(analyser);
    return {source, analyser, samples:new Float32Array(512)};
  }
  function clearMeter(value) { if (value) { value.source.disconnect(); value.analyser.disconnect(); } }
  function peak(value, enabled) {
    if (!value || !enabled) return 0;
    value.analyser.getFloatTimeDomainData(value.samples);
    let result = 0;
    for (const sample of value.samples) result = Math.max(result, Math.abs(sample));
    return Math.round(Math.min(1, result) * 65535);
  }
  async function select(kind, name) {
    const list = await devices(kind);
    const device = list.find(d => name == null ? d.isDefault : d.name === name);
    if (!device) throw new Error('selected device unavailable');
    return device.id;
  }
  async function close() {
    if (closed) return;
    closed = true; note('requested_close'); muted = suppressed = true;
    audio.muted = true;
    if (input) input.getTracks().forEach(track => { track.enabled = false; track.stop(); });
    if (peer) peer.close();
    audio.srcObject = null;
    audio.pause();
    clearMeter(inputMeter); clearMeter(outputMeter);
    if (context) await context.close();
  }
  async function handle(message) {
    const kind = message.type;
    if (kind !== 'close') check();
    if (kind === 'listDevices') {
      if (!['input','output'].includes(message.kind)) throw new Error('invalid device kind');
      return {type:'deviceList', devices:(await devices(message.kind)).map(({id,...d}) => d)};
    }
    if (kind === 'startTransport') {
      if (peer || closed) throw new Error('invalid transport state');
      peer = new RTCPeerConnection({iceServers:[]});
      peer.addTransceiver('audio', {direction:'sendrecv'});
      channel = peer.createDataChannel('oai-events');
      channel.onopen = () => { note('channel_open'); readyResolve(); };
      channel.onclose = () => { note('channel_close'); if (!closed) { fail('data channel closed'); readyReject(new Error(failure)); } };
      channel.onerror = event => { const entry = note('channel_error', undefined, event.error); firstError ||= entry; };
      peer.oniceconnectionstatechange = () => note('ice_state');
      peer.ondatachannel = event => event.channel.close();
      peer.ontrack = event => {
        if (event.track.kind !== 'audio' || closed) return;
        incoming = new MediaStream([event.track]);
        audio.srcObject = incoming;
        audio.muted = suppressed;
        audio.play().catch(() => { fail('speaker playback unavailable'); });
        if (context) { clearMeter(outputMeter); outputMeter=meter(incoming); }
      };
      peer.onconnectionstatechange = () => {
        note('peer_state');
        if (!closed && peer.connectionState === 'failed') fail('transport failed');
      };
      await peer.setLocalDescription(await peer.createOffer());
      if (peer.iceGatheringState !== 'complete') {
        await new Promise((resolve, reject) => {
          const timer=setTimeout(() => { peer.removeEventListener('icegatheringstatechange', changed); reject(new Error('ICE gathering timeout')); }, 10000);
          function changed() { if (peer.iceGatheringState === 'complete') { clearTimeout(timer); peer.removeEventListener('icegatheringstatechange', changed); resolve(); } }
          peer.addEventListener('icegatheringstatechange', changed);
          changed();
        });
      }
      return {type:'offer', sdp:peer.localDescription.sdp};
    }
    if (kind === 'applyAnswer') {
      if (!peer || answered || typeof message.sdp !== 'string' || message.sdp.length > 65536) throw new Error('invalid answer');
      await peer.setRemoteDescription({type:'answer',sdp:message.sdp});
      let timer;
      const result = await Promise.race([ready.then(() => true), new Promise(resolve => { timer=setTimeout(() => resolve(false), 20000); })]);
      clearTimeout(timer);
      if (!result) return {type:'transportTimedOut'};
      answered = true;
      return {type:'transportReady'};
    }
    if (kind === 'openDevices') {
      if (!answered || input || closed) throw new Error('invalid device state');
      const selection=message.selection;
      if (selection.channel != null && (selection.channel.length !== 1 || selection.channel[0] !== 1)) throw new Error('browser capture supports mono only');
      const inputId = await select('input', selection.microphone);
      const outputId = await select('output', selection.speaker);
      input = await navigator.mediaDevices.getUserMedia({audio:{deviceId:{exact:inputId},channelCount:1,
        echoCancellation:true,noiseSuppression:true,autoGainControl:true},video:false});
      const track = input.getAudioTracks()[0];
      track.enabled = false;
      track.onended = () => { if (!closed) fail('microphone ended'); };
      if (typeof audio.setSinkId !== 'function') throw new Error('speaker selection unavailable');
      await audio.setSinkId(outputId);
      const transceiver = peer.getTransceivers().find(t => t.receiver.track.kind === 'audio');
      await transceiver.sender.replaceTrack(track);
      context = new AudioContext();
      await context.resume();
      inputMeter = meter(input);
      if (incoming) outputMeter = meter(incoming);
      audio.muted = true;
      if (incoming) await audio.play();
      return {type:'devicesOpened'};
    }
    if (kind === 'setAudioControls') {
      if (!input || closed) throw new Error('devices not open');
      const c=message.controls;
      if (typeof c.microphoneMuted !== 'boolean' || typeof c.speakerSuppressed !== 'boolean') throw new Error('invalid controls');
      muted=c.microphoneMuted; suppressed=c.speakerSuppressed;
      input.getAudioTracks().forEach(track => { track.enabled = !muted; });
      // Keep the live stream advancing while muted; never pause and replay it.
      audio.muted=suppressed;
      return {type:'audioControlsApplied'};
    }
    if (kind === 'inspectAudio') return {type:'audioState',state:{microphonePeak:peak(inputMeter,!muted),speakerPeak:peak(outputMeter,!suppressed)}};
    if (kind === 'close') { await close(); return {type:'closed'}; }
    throw new Error('unknown request');
  }
  async function diagnostics() {
    const track = input && input.getAudioTracks()[0];
    const sample = {capture_enabled:track ? track.enabled : null,
      capture_muted:track ? track.muted : null, capture_ready_state:track ? track.readyState : null,
      audio_context_state:context ? context.state : null, peer_state:peer ? peer.connectionState : null,
      packets_sent:null, bytes_sent:null, audio_level:null, total_audio_energy:null};
    if (peer) {
      const stats = await peer.getStats();
      stats.forEach(report => {
        if (report.type === 'outbound-rtp' && (report.kind || report.mediaType) === 'audio') {
          if (Number.isFinite(report.packetsSent)) sample.packets_sent = (sample.packets_sent || 0) + report.packetsSent;
          if (Number.isFinite(report.bytesSent)) sample.bytes_sent = (sample.bytes_sent || 0) + report.bytesSent;
        }
        if (report.type === 'media-source' && (report.kind || report.mediaType) === 'audio') {
          if (Number.isFinite(report.audioLevel)) sample.audio_level = Math.max(sample.audio_level || 0, report.audioLevel);
          if (Number.isFinite(report.totalAudioEnergy)) sample.total_audio_energy = (sample.total_audio_energy || 0) + report.totalAudioEnergy;
        }
      });
    }
    return sample;
  }
  return {handle, close, diagnostics, lifecycle};
})();
</script>'''


def read_message(stream=None):
    stream = stream or sys.stdin.buffer
    def exact(count):
        result = bytearray()
        while len(result) < count:
            part = stream.read(count - len(result))
            if not part:
                raise EOFError
            result.extend(part)
        return bytes(result)
    size = struct.unpack('>I', exact(4))[0]
    if not 0 < size <= 131072:
        raise ValueError('invalid frame size')
    message = json.loads(exact(size))
    if not isinstance(message, dict):
        raise ValueError('invalid frame')
    return message


def reply(message, stream=None):
    stream = stream or sys.stdout.buffer
    data = json.dumps(message, separators=(',', ':')).encode()
    if len(data) > 131072:
        raise ValueError('reply exceeds frame bound')
    stream.write(struct.pack('>I', len(data)) + data)
    stream.flush()


class Host:
    def __init__(self):
        self.server = self.driver = self.browser = self.context = self.page = None
        self.connections = set()
        self.path = '/' + secrets.token_hex(16)
        self.diagnostics_due = 0
        self.diagnostics_task = None
        self.diagnostics_rows = deque(maxlen=100)
        try:
            DIAGNOSTICS_PATH.write_text('')
        except OSError:
            pass

    async def serve(self, reader, writer):
        self.connections.add(writer)
        try:
            request = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 2)
            first = request.split(b'\r\n', 1)[0].decode('ascii')
            if first != 'GET ' + self.path + ' HTTP/1.1':
                writer.write(b'HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            else:
                body = PAGE.encode()
                headers = 'HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nCache-Control: no-store\r\nContent-Length: ' + str(len(body)) + '\r\nConnection: close\r\n\r\n'
                writer.write(headers.encode() + body)
            await writer.drain()
        except (TimeoutError, ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, UnicodeError):
            pass
        finally:
            self.connections.discard(writer)
            writer.close()
            await writer.wait_closed()

    async def initialize(self):
        if self.driver:
            raise ValueError('runtime already initialized')
        from playwright.async_api import async_playwright
        paths = [Path(os.environ.get(key, '')) / 'Microsoft/Edge/Application/msedge.exe'
                 for key in ('PROGRAMFILES(X86)', 'PROGRAMFILES', 'LOCALAPPDATA')]
        executable = next((str(path) for path in paths if path.is_file()), None)
        if executable is None:
            raise RuntimeError('installed Edge unavailable')
        self.server = await asyncio.start_server(self.serve, '127.0.0.1', 0, limit=8192)
        port = self.server.sockets[0].getsockname()[1]
        origin = 'http://127.0.0.1:' + str(port)
        self.driver = await async_playwright().start()
        self.browser = await self.driver.chromium.launch(executable_path=executable, headless=True,
            ignore_default_args=['--mute-audio'], args=['--autoplay-policy=no-user-gesture-required',
                '--disable-background-timer-throttling','--disable-backgrounding-occluded-windows',
                '--disable-renderer-backgrounding','--no-first-run'])
        self.context = await self.browser.new_context()
        await self.context.grant_permissions(['microphone'], origin=origin)
        self.page = await self.context.new_page()
        await self.page.goto(origin + self.path, wait_until='load')
        await self.page.wait_for_function("typeof window.voice === 'object'")
        return {'type':'runtimeReady'}

    async def list_devices(self, kind):
        if kind not in ('input', 'output'):
            raise ValueError('invalid device kind')
        flow = 'Capture' if kind == 'input' else 'Render'
        script = r"""
$ErrorActionPreference = 'Stop'
Add-Type -Path (Join-Path $env:LOCALAPPDATA 'CodexVoiceBridge/diagnostics/NAudio.dll')
$enumerator = New-Object NAudio.CoreAudioApi.MMDeviceEnumerator
try {
    $flow = [NAudio.CoreAudioApi.DataFlow]::FLOW
    $defaultId = $null
    try { $default = $enumerator.GetDefaultAudioEndpoint($flow, [NAudio.CoreAudioApi.Role]::Console); $defaultId = $default.ID; $default.Dispose() } catch {}
    $devices = @($enumerator.EnumerateAudioEndPoints($flow, [NAudio.CoreAudioApi.DeviceState]::Active) | ForEach-Object {
        try { @{name=$_.FriendlyName; channels=1; isDefault=($_.ID -eq $defaultId)} } finally { $_.Dispose() }
    })
    ConvertTo-Json -InputObject $devices -Compress
} finally { $enumerator.Dispose() }
""".replace('::FLOW', '::' + flow)
        encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
        executable = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        result = await asyncio.to_thread(subprocess.run,
            [str(executable), '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
            capture_output=True, text=True, timeout=3.5, check=True)
        return {'type': 'deviceList', 'devices': json.loads(result.stdout)}

    async def handle(self, message):
        if message.get('type') == 'listDevices':
            return await self.list_devices(message.get('kind'))
        if message.get('type') == 'close' and not self.page:
            return {'type': 'closed'}
        if message.get('type') == 'initializeRuntime':
            return await self.initialize()
        if not self.page:
            raise ValueError('runtime not initialized')
        result = await self.page.evaluate('(message) => window.voice.handle(message)', message)
        if (message.get('type') == 'inspectAudio' and time.monotonic() >= self.diagnostics_due
                and (self.diagnostics_task is None or self.diagnostics_task.done())):
            self.diagnostics_due = time.monotonic() + 2
            self.diagnostics_task = asyncio.create_task(self.sample_diagnostics())
        return result

    async def sample_diagnostics(self):
        try:
            sample = await asyncio.wait_for(self.page.evaluate('() => window.voice.diagnostics()'), .5)
            if not isinstance(sample, dict):
                return
            safe = {'type': 'voice_diagnostics'}
            for key in ('capture_enabled', 'capture_muted'):
                safe[key] = sample.get(key) if isinstance(sample.get(key), bool) else None
            states = {'capture_ready_state': {'live', 'ended'},
                      'audio_context_state': {'running', 'suspended', 'closed', 'interrupted'},
                      'peer_state': {'new', 'connecting', 'connected', 'disconnected', 'failed', 'closed'}}
            for key, allowed in states.items():
                value = sample.get(key)
                safe[key] = value if isinstance(value, str) and value in allowed else None
            for key in ('packets_sent', 'bytes_sent', 'audio_level', 'total_audio_energy'):
                value = sample.get(key)
                safe[key] = value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None
            await asyncio.to_thread(self.record_diagnostics, safe)
        except (Exception, asyncio.CancelledError):
            pass

    def record_diagnostics(self, sample):
        sample = dict(sample, timestamp=datetime.now(timezone.utc).isoformat(), pid=os.getpid())
        line = json.dumps(sample, separators=(',', ':'), allow_nan=False)
        self.diagnostics_rows.append(line)
        try:
            DIAGNOSTICS_PATH.write_text('\n'.join(self.diagnostics_rows) + '\n')
        except OSError:
            pass
        print(line, file=sys.stderr, flush=True)

    async def failure_lifecycle(self):
        if self.page:
            try:
                return await asyncio.wait_for(self.page.evaluate('() => window.voice.lifecycle()'), .25)
            except Exception:
                pass
        return {}

    async def close(self):
        if self.diagnostics_task and not self.diagnostics_task.done():
            self.diagnostics_task.cancel()
            try:
                await self.diagnostics_task
            except asyncio.CancelledError:
                pass
        try:
            if self.page and not self.page.is_closed():
                try:
                    await asyncio.wait_for(self.page.evaluate('() => window.voice.close()'), 0.4)
                except Exception:
                    pass
            for resource, method in ((self.browser, 'close'), (self.driver, 'stop')):
                if resource:
                    try:
                        await asyncio.wait_for(getattr(resource, method)(), 0.9)
                    except Exception:
                        pass
        finally:
            if self.server:
                self.server.close()
            for writer in tuple(self.connections):
                writer.close()
            if self.server:
                await self.server.wait_closed()
            self.page = self.browser = self.driver = self.server = None


def safe_lifecycle(value):
    if not isinstance(value, dict):
        return {}
    allowed = {
        'event': {'channel_open', 'channel_close', 'channel_error', 'ice_state', 'peer_state', 'failure', 'requested_close'},
        'reason': {'data channel closed', 'transport failed', 'microphone ended', 'speaker playback unavailable'},
        'peer': {'new', 'connecting', 'connected', 'disconnected', 'failed', 'closed'},
        'ice': {'new', 'checking', 'connected', 'completed', 'disconnected', 'failed', 'closed'},
        'channel': {'connecting', 'open', 'closing', 'closed'},
        'error_detail': {'data-channel-failure', 'dtls-failure', 'fingerprint-failure', 'sctp-failure', 'sdp-syntax-error', 'hardware-encoder-not-available', 'hardware-encoder-error'},
    }
    def clean(row):
        if not isinstance(row, dict):
            return {}
        result = {key: row[key] for key, choices in allowed.items()
                  if isinstance(row.get(key), str) and row[key] in choices}
        for key, maximum in [('time_ms', 10**15), ('sctp_cause', 65535)]:
            if type(row.get(key)) is int and 0 <= row[key] <= maximum:
                result[key] = row[key]
        if type(row.get('requested_close')) is bool:
            result['requested_close'] = row['requested_close']
        return result
    rows = value.get('events')
    return {'events': [clean(row) for row in rows[-32:]] if isinstance(rows, list) else [],
            'first_failure': clean(value.get('first_failure')),
            'first_error': clean(value.get('first_error'))}


def record_failure(error, stage, path=None, lifecycle=None):
    categories = {
        'data channel closed': 'data_channel_closed',
        'transport failed': 'transport_failed',
        'microphone ended': 'microphone_ended',
        'speaker playback unavailable': 'speaker_playback_unavailable',
        'ICE gathering timeout': 'ice_gathering_timeout',
        'runtime not initialized': 'runtime_not_initialized',
        'Target page, context or browser has been closed': 'browser_closed',
    }
    detail = str(error)
    reason = next((value for key, value in categories.items() if key in detail), 'unclassified')
    stages = {'handshake', 'read_request', 'initializeRuntime', 'listDevices', 'startTransport',
              'applyAnswer', 'openDevices', 'setAudioControls', 'inspectAudio', 'close'}
    error_types = {'Error', 'TimeoutError', 'ValueError', 'OSError', 'BrokenPipeError', 'EOFError'}
    record = {'type': 'voice_failure', 'timestamp': datetime.now(timezone.utc).isoformat(),
              'pid': os.getpid(), 'stage': stage if isinstance(stage, str) and stage in stages else 'unknown',
              'reason': reason, 'exception': type(error).__name__ if type(error).__name__ in error_types else 'other'}
    record['lifecycle'] = safe_lifecycle(lifecycle)
    text = json.dumps(record, separators=(',', ':'))
    print(text, file=sys.stderr, flush=True)
    target = path or Path(__file__).with_name('voice-last-failure.json')
    temporary = target.with_name(target.name + '.' + str(os.getpid()) + '.tmp')
    try:
        temporary.write_text(text + '\n')
        os.replace(temporary, target)
    except OSError:
        pass
    return record


async def main():
    host = Host()
    stage = 'handshake'
    try:
        hello = await asyncio.to_thread(read_message)
        if hello != {'type':'hello','protocol':1,'buildCommit':COMMIT}:
            raise ValueError('incompatible host protocol')
        reply({'type':'ready'})
        while True:
            stage = 'read_request'
            message = await asyncio.to_thread(read_message)
            stage = message.get('type')
            result = await host.handle(message)
            reply(result)
            if message.get('type') == 'close':
                break
    except EOFError:
        pass
    except Exception as error:
        record_failure(error, stage, lifecycle=await host.failure_lifecycle())
        raise
    finally:
        await host.close()


def self_test():
    stream = io.BytesIO()
    expected = {'type':'hello','protocol':1,'buildCommit':COMMIT}
    reply(expected, stream)
    stream.seek(0)
    assert read_message(stream) == expected
    for bad in (b'\0\0\0\0', struct.pack('>I',131073), struct.pack('>I',2)+b'[]'):
        try:
            read_message(io.BytesIO(bad))
        except ValueError:
            continue
        raise AssertionError('invalid frame accepted')
    print('PASS: framed protocol roundtrip and invalid-length/type rejection; no audio/browser opened')


if __name__ == '__main__':
    if sys.argv[1:] == ['--build-commit']:
        print(COMMIT)
    elif sys.argv[1:] == ['--self-test']:
        self_test()
    elif sys.argv[1:]:
        sys.exit(2)
    else:
        if os.name == 'nt':
            import msvcrt
            msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
            msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
        try:
            asyncio.run(main())
        except Exception as error:
            print('Browser media adapter failed: ' + type(error).__name__, file=sys.stderr, flush=True)
            sys.exit(23)
