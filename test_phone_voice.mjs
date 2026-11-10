import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

function load() {
  const context = vm.createContext({module: {exports: {}}, setTimeout, clearTimeout, Promise, Float32Array, JSON, Math, String});
  vm.runInContext(readFileSync(new URL('./phone-voice.js', import.meta.url), 'utf8'), context);
  return context.module.exports;
}

// Values created inside the vm realm have foreign prototypes; compare their JSON form.
const plain = value => JSON.parse(JSON.stringify(value));

function environment() {
  const log = [];
  const track = {kind: 'audio', enabled: true, stopped: false, stop() { this.stopped = true; }};
  class Peer {
    constructor() { this.iceGatheringState = 'complete'; this.closed = false; Peer.last = this; }
    addTransceiver() { this.transceiver = {receiver: {track: {kind: 'audio'}}, sender: {replaceTrack: async t => { this.sent = t; }}}; }
    createDataChannel() { this.channel = {}; return this.channel; }
    getTransceivers() { return [this.transceiver]; }
    async createOffer() { return {type: 'offer', sdp: 'v=phone'}; }
    async setLocalDescription(description) { this.localDescription = description; }
    async setRemoteDescription(description) { this.remote = description; this.channel.onopen(); }
    close() { this.closed = true; }
  }
  const audio = {muted: true, srcObject: null, plays: 0, play() { this.plays += 1; return Promise.resolve(); }, pause() {}};
  const node = {connect() {}, disconnect() {}};
  const env = {
    RTCPeerConnection: Peer, MediaStream: class { constructor(tracks) { this.tracks = tracks; } getTracks() { return this.tracks; } },
    mediaDevices: {getUserMedia: async constraints => { log.push(constraints); return {getAudioTracks: () => [track], getTracks: () => [track]}; }},
    userGesture: () => true,
    AudioContext: class { state = 'running'; createMediaStreamSource() { return node; } createAnalyser() { return {...node, getFloatTimeDomainData() {}}; } async resume() {} async close() { this.state = 'closed'; } },
    audio,
  };
  return {env, Peer, track, audio, log};
}

test('phone runtime answers the native voice-host protocol with default devices and no setSinkId', async () => {
  const {createVoiceRuntime, createPhoneMedia} = load();
  const {env, Peer, track, audio} = environment();
  const media = createPhoneMedia(env);
  await media.activate();
  const runtime = createVoiceRuntime(env, media);
  assert.deepEqual(plain(await runtime.handle({type: 'hello', protocol: 1})), {type: 'ready'});
  assert.deepEqual(plain(await runtime.handle({type: 'initializeRuntime'})), {type: 'runtimeReady'});
  assert.equal((plain(await runtime.handle({type: 'listDevices', kind: 'input'}))).devices[0].isDefault, true);
  assert.deepEqual(plain(await runtime.handle({type: 'startTransport'})), {type: 'offer', sdp: 'v=phone'});
  assert.deepEqual(plain(await runtime.handle({type: 'applyAnswer', sdp: 'v=answer'})), {type: 'transportReady'});
  assert.deepEqual(plain(await runtime.handle({type: 'openDevices', selection: {}})), {type: 'devicesOpened'});
  assert.equal(Peer.last.sent, track);
  assert.equal(track.enabled, false);
  assert.deepEqual(plain(await runtime.handle({type: 'setAudioControls', controls: {microphoneMuted: false, speakerSuppressed: false}})),
    {type: 'audioControlsApplied'});
  assert.equal(track.enabled, false);
  runtime.setTalking(true);
  assert.equal(track.enabled, true);
  assert.equal(audio.muted, false);
  assert.deepEqual(plain(await runtime.handle({type: 'close'})), {type: 'closed'});
  assert.equal(track.stopped, false);
  await media.release();
  assert.equal(track.stopped, true);
  assert.equal(Peer.last.closed, true);
  assert.equal(audio.muted, true);
});

test('a remote track arriving after close never restarts playback', async () => {
  const {createVoiceRuntime, createPhoneMedia} = load();
  const {env, Peer, audio} = environment();
  const media = createPhoneMedia(env);
  await media.activate();
  const runtime = createVoiceRuntime(env, media);
  await runtime.handle({type: 'startTransport'});
  await runtime.handle({type: 'close'});
  const plays = audio.plays;
  Peer.last.ontrack({track: {kind: 'audio'}});
  assert.equal(audio.plays, plays);
  assert.equal(audio.srcObject, null);
  await assert.rejects(runtime.handle({type: 'startTransport'}));
});

test('relay client authenticates first, tags replies by session and closes the previous session', async () => {
  const {connectPhoneVoice, createPhoneMedia} = load();
  const {env, Peer} = environment();
  const sent = [];
  class Socket { static OPEN = 1; readyState = 1; constructor(url) { this.url = url; Socket.last = this; } send(text) { sent.push(JSON.parse(text)); } }
  env.WebSocket = Socket;
  const statuses = [];
  const media = createPhoneMedia(env); await media.activate();
  connectPhoneVoice(env, 'ws://localhost/ws', 'secret-token', status => statuses.push(status), media);
  Socket.last.onopen();
  assert.deepEqual(sent[0], {type: 'auth', token: 'secret-token'});
  await Socket.last.onmessage({data: JSON.stringify({session: 1, requestId: 1, request: {type: 'startTransport'}})});
  const first = Peer.last;
  await Socket.last.onmessage({data: JSON.stringify({session: 2, requestId: 2, request: {type: 'hello'}})});
  assert.equal(first.closed, true);
  assert.deepEqual(sent.slice(1).map(message => message.session), [1, 2]);
  await Socket.last.onmessage({data: JSON.stringify({session: 2, requestId: 3, request: {type: 'bogus'}})});
  assert.equal(sent.at(-1).response.type, 'error');
});

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
}

async function opened(env, media, api) {
  const runtime = api.createVoiceRuntime(env, media);
  await runtime.handle({type: 'startTransport'});
  await runtime.handle({type: 'applyAnswer', sdp: 'v=answer'});
  await runtime.handle({type: 'openDevices', selection: {}});
  return runtime;
}

test('activation must start in gesture and late capture is stopped after cancellation', async () => {
  const api = load(), {env, track} = environment();
  env.userGesture = () => false;
  const media = api.createPhoneMedia(env);
  await assert.rejects(media.activate(), /gesture/);
  env.userGesture = () => true;
  const gate = deferred();
  env.mediaDevices.getUserMedia = () => gate.promise;
  const activating = media.activate();
  await media.release();
  gate.resolve({getTracks: () => [track], getAudioTracks: () => [track]});
  await assert.rejects(activating, /cancelled/);
  assert.equal(track.stopped, true);
  assert.throws(media.acquire, /activation required/);
});

test('ordinary session replacement retains capture and running audio context without another gesture', async () => {
  const api = load(), {env, track, log} = environment();
  const media = api.createPhoneMedia(env); await media.activate();
  const firstContext = media.acquire().context;
  env.userGesture = () => false;
  const a = await opened(env, media, api);
  await a.close();
  const b = await opened(env, media, api);
  await b.close();
  const returned = await opened(env, media, api);
  assert.equal(log.length, 1);
  assert.equal(media.acquire().context, firstContext);
  assert.equal(firstContext.state, 'running');
  assert.equal(track.stopped, false);
  await returned.close(); await media.release();
  assert.equal(track.stopped, true);
  assert.equal(firstContext.state, 'closed');
});

test('close during replaceTrack prevents obsolete devicesOpened and does not create a new context', async () => {
  const api = load(), {env, Peer, track} = environment();
  const media = api.createPhoneMedia(env); await media.activate();
  const context = media.acquire().context;
  const runtime = api.createVoiceRuntime(env, media);
  await runtime.handle({type: 'startTransport'}); await runtime.handle({type: 'applyAnswer', sdp: 'v=answer'});
  const gate = deferred(); Peer.last.transceiver.sender.replaceTrack = () => gate.promise;
  const pending = runtime.handle({type: 'openDevices', selection: {}});
  await runtime.close(); gate.resolve();
  await assert.rejects(pending, /session closed/);
  assert.equal(track.enabled, false);
  assert.equal(media.acquire().context, context);
  await media.release();
});

test('close during delayed answer never reports transportReady', async () => {
  const api = load(), {env, Peer} = environment();
  const media = api.createPhoneMedia(env); await media.activate();
  const runtime = api.createVoiceRuntime(env, media); await runtime.handle({type: 'startTransport'});
  const gate = deferred(); Peer.last.setRemoteDescription = () => gate.promise;
  const pending = runtime.handle({type: 'applyAnswer', sdp: 'v=answer'});
  await runtime.close(); gate.resolve();
  await assert.rejects(pending, /session closed/);
  await media.release();
});

test('stale sessions and duplicate requests cannot close current peer or emit a new response', async () => {
  const api = load(), {env, Peer} = environment();
  const media = api.createPhoneMedia(env); await media.activate();
  const sent = [], statuses = [];
  class Socket { static OPEN = 1; readyState = 1; send(text) { sent.push(JSON.parse(text)); } }
  env.WebSocket = Socket;
  const socket = api.connectPhoneVoice(env, 'ws://localhost', 'synthetic', s => statuses.push(s), media);
  await socket.onmessage({data: JSON.stringify({type: 'attached'})});
  await socket.onmessage({data: JSON.stringify({session: 2, requestId: 1, request: {type: 'startTransport'}})});
  const current = Peer.last;
  await socket.onmessage({data: JSON.stringify({session: 1, requestId: 2, request: {type: 'close'}})});
  await socket.onmessage({data: JSON.stringify({session: 2, requestId: 1, request: {type: 'close'}})});
  assert.equal(current.closed, false);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].requestId, 1);
  assert.equal(statuses.includes('in voice'), false);
  assert.equal(statuses[0], 'paired; waiting for session');
  socket.onclose();
  assert.equal(current.closed, true);
  assert.throws(media.acquire, /activation required/);
});

test('late answer callback cannot change new runtime status or send an obsolete response', async () => {
  const api = load(), {env, Peer} = environment();
  const media = api.createPhoneMedia(env); await media.activate();
  const sent = [], statuses = [];
  class Socket { static OPEN = 1; readyState = 1; send(text) { sent.push(JSON.parse(text)); } }
  env.WebSocket = Socket;
  const socket = api.connectPhoneVoice(env, 'ws://localhost', 'synthetic', s => statuses.push(s), media);
  await socket.onmessage({data: JSON.stringify({session: 1, requestId: 1, request: {type: 'startTransport'}})});
  const gate = deferred(); Peer.last.setRemoteDescription = () => gate.promise;
  const pending = socket.onmessage({data: JSON.stringify({session: 1, requestId: 2, request: {type: 'applyAnswer', sdp: 'v=answer'}})});
  await socket.onmessage({data: JSON.stringify({session: 2, requestId: 3, request: {type: 'hello'}})});
  gate.resolve(); await pending;
  assert.deepEqual(sent.map(s => [s.session, s.requestId]), [[1, 1], [2, 3]]);
  assert.equal(statuses.at(-1), 'session connected');
  socket.onclose();
});

test('suspended context and denied playback never produce devicesOpened', async () => {
  const api = load(), {env, Peer, audio} = environment();
  const media = api.createPhoneMedia(env); await media.activate();
  const runtime = api.createVoiceRuntime(env, media);
  await runtime.handle({type: 'startTransport'}); await runtime.handle({type: 'applyAnswer', sdp: 'v=answer'});
  media.acquire().context.state = 'suspended';
  await assert.rejects(runtime.handle({type: 'openDevices', selection: {}}), /activation required/);
  await runtime.close(); await media.release();
  const next = api.createPhoneMedia(env); await next.activate();
  const second = api.createVoiceRuntime(env, next);
  await second.handle({type: 'startTransport'}); await second.handle({type: 'applyAnswer', sdp: 'v=answer'});
  Peer.last.ontrack({track: {kind: 'audio'}});
  audio.play = async () => { throw new Error('gesture required'); };
  await assert.rejects(second.handle({type: 'openDevices', selection: {}}), /gesture required/);
  await second.close(); await next.release();
});

test('device loss is surfaced on native inspectAudio poll', async () => {
  const api = load(), {env, track} = environment();
  const media = api.createPhoneMedia(env); await media.activate();
  const runtime = await opened(env, media, api);
  await track.onended();
  await assert.rejects(runtime.handle({type: 'inspectAudio'}), /activation required/);
  await runtime.close();
});

test('phone hold gate respects host mute and requires fresh hold after replacement', async () => {
  const api = load(), {env, track} = environment();
  const media = api.createPhoneMedia(env); await media.activate();
  const first = await opened(env, media, api);
  assert.equal(first.setTalking(true), false);
  const host = microphoneMuted => first.handle({type: 'setAudioControls', controls: {microphoneMuted, speakerSuppressed: false}});
  await host(false);
  assert.equal(track.enabled, false);
  first.setTalking(true); assert.equal(track.enabled, true);
  first.setTalking(false); assert.equal(track.enabled, false);
  first.setTalking(true); await host(true); assert.equal(track.enabled, false);
  await host(false); assert.equal(track.enabled, false);
  first.setTalking(true); await first.close();
  const second = await opened(env, media, api);
  await second.handle({type: 'setAudioControls', controls: {microphoneMuted: false, speakerSuppressed: false}});
  assert.equal(first.setTalking(true), false);
  assert.equal(track.enabled, false);
  second.setTalking(true); assert.equal(track.enabled, true);
  first.setTalking(false); first.setPlaybackMuted(true);
  assert.equal(track.enabled, true);
  await second.close(); await media.release();
});

test('local sound mute survives host updates and late audio without closing peer or microphone', async () => {
  const api = load(), {env, track, audio, Peer} = environment();
  const media = api.createPhoneMedia(env); await media.activate();
  const runtime = await opened(env, media, api);
  const host = speakerSuppressed => runtime.handle({type: 'setAudioControls', controls: {microphoneMuted: false, speakerSuppressed}});
  await host(false); runtime.setTalking(true);
  runtime.setPlaybackMuted(true);
  assert.equal(audio.muted, true); assert.equal(track.enabled, true); assert.equal(Peer.last.closed, false);
  await host(false); Peer.last.ontrack({track: {kind: 'audio'}});
  assert.equal(audio.muted, true); assert.equal(track.enabled, true);
  await host(true); runtime.setPlaybackMuted(false); assert.equal(audio.muted, true);
  await host(false); assert.equal(audio.muted, false);
  await runtime.close(); await media.release();
});

class Events {
  handlers = {}; attrs = {};
  addEventListener(name, fn) { (this.handlers[name] ||= []).push(fn); }
  setAttribute(key, value) { this.attrs[key] = value; }
  setPointerCapture(id) { this.captured = id; }
  fire(name, values = {}) { for (const fn of this.handlers[name] || []) fn({preventDefault() {}, ...values}); }
}

test('actual phone control bindings release on every cancellation and ignore held key repeats', () => {
  const {bindPhoneControls} = load();
  for (const cancel of ['pointerup', 'pointercancel', 'lostpointercapture', 'blur', 'window-blur', 'pagehide', 'hidden']) {
    const talk = new Events(), playback = new Events(), page = new Events(), window = new Events();
    const calls = [], socket = {setTalking(value) { calls.push(value); return value; }, setPlaybackMuted() {}};
    bindPhoneControls(talk, playback, page, window, () => socket);
    talk.fire('pointerdown', {button: 0, pointerId: 2});
    assert.equal(calls.at(-1), true);
    if (cancel === 'hidden') { page.hidden = true; page.fire('visibilitychange'); }
    else if (cancel === 'window-blur') window.fire('blur');
    else if (cancel === 'pagehide') window.fire('pagehide');
    else talk.fire(cancel, {pointerId: 2});
    assert.equal(calls.at(-1), false, cancel);
    assert.equal(talk.attrs['aria-pressed'], 'false');
  }
  const talk = new Events(), playback = new Events(), page = new Events(), window = new Events();
  const calls = [], sound = [];
  bindPhoneControls(talk, playback, page, window, () => ({setTalking(value) { calls.push(value); return value; }, setPlaybackMuted(value) { sound.push(value); }}));
  talk.fire('keydown', {code: 'Space'}); talk.fire('keydown', {code: 'Space', repeat: true});
  assert.deepEqual(calls, [true]);
  talk.fire('keyup', {code: 'Space'}); assert.deepEqual(calls, [true, false]);
  playback.fire('click'); playback.fire('click'); assert.deepEqual(sound, [true, false]);
});

test('socket controls reset hold on switching and disconnect, retain playback mute across switches', async () => {
  const api = load(), {env, track, audio} = environment();
  class Socket { static OPEN = 1; readyState = 1; send() {} }
  env.WebSocket = Socket;
  const media = api.createPhoneMedia(env); await media.activate();
  const socket = api.connectPhoneVoice(env, 'ws://synthetic', 'synthetic', () => {}, media);
  let id = 0;
  const send = (session, request) => socket.onmessage({data: JSON.stringify({session, requestId: ++id, request})});
  async function start(session) {
    await send(session, {type: 'startTransport'}); await send(session, {type: 'applyAnswer', sdp: 'answer'});
    await send(session, {type: 'openDevices', selection: {}});
    await send(session, {type: 'setAudioControls', controls: {microphoneMuted: false, speakerSuppressed: false}});
  }
  await start(1); socket.setTalking(true); socket.setPlaybackMuted(true);
  assert.equal(track.enabled, true);
  await start(2); assert.equal(track.enabled, false); assert.equal(audio.muted, true);
  socket.setTalking(true); assert.equal(track.enabled, true);
  socket.onclose(); assert.equal(track.enabled, false); assert.equal(socket.setTalking(true), false);
  assert.equal(track.stopped, true);
});
