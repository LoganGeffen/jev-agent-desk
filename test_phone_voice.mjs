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
    AudioContext: class { createMediaStreamSource() { return node; } createAnalyser() { return {...node, getFloatTimeDomainData() {}}; } async resume() {} async close() {} },
    audio,
  };
  return {env, Peer, track, audio, log};
}

test('phone runtime answers the native voice-host protocol with default devices and no setSinkId', async () => {
  const {createVoiceRuntime} = load();
  const {env, Peer, track, audio} = environment();
  const runtime = createVoiceRuntime(env);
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
  assert.equal(track.enabled, true);
  assert.equal(audio.muted, false);
  assert.deepEqual(plain(await runtime.handle({type: 'close'})), {type: 'closed'});
  assert.equal(track.stopped, true);
  assert.equal(Peer.last.closed, true);
  assert.equal(audio.muted, true);
});

test('a remote track arriving after close never restarts playback', async () => {
  const {createVoiceRuntime} = load();
  const {env, Peer, audio} = environment();
  const runtime = createVoiceRuntime(env);
  await runtime.handle({type: 'startTransport'});
  await runtime.handle({type: 'close'});
  const plays = audio.plays;
  Peer.last.ontrack({track: {kind: 'audio'}});
  assert.equal(audio.plays, plays);
  assert.equal(audio.srcObject, null);
  await assert.rejects(runtime.handle({type: 'startTransport'}));
});

test('relay client authenticates first, tags replies by session and closes the previous session', async () => {
  const {connectPhoneVoice} = load();
  const {env, Peer} = environment();
  const sent = [];
  class Socket { static OPEN = 1; readyState = 1; constructor(url) { this.url = url; Socket.last = this; } send(text) { sent.push(JSON.parse(text)); } }
  env.WebSocket = Socket;
  const statuses = [];
  connectPhoneVoice(env, 'ws://localhost/ws', 'secret-token', status => statuses.push(status));
  Socket.last.onopen();
  assert.deepEqual(sent[0], {type: 'auth', token: 'secret-token'});
  await Socket.last.onmessage({data: JSON.stringify({session: 1, request: {type: 'startTransport'}})});
  const first = Peer.last;
  await Socket.last.onmessage({data: JSON.stringify({session: 2, request: {type: 'hello'}})});
  assert.equal(first.closed, true);
  assert.deepEqual(sent.slice(1).map(message => message.session), [1, 2]);
  await Socket.last.onmessage({data: JSON.stringify({session: 2, request: {type: 'bogus'}})});
  assert.equal(sent.at(-1).response.type, 'error');
});
