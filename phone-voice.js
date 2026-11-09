// Phone browser as the media endpoint of a native Codex voice session. Codex on the laptop keeps the
// thread, credentials and signalling; this page only answers the voice-host protocol with WebRTC media.
// Adapted from the installed Windows bridge page; phones use default devices and may lack setSinkId.
function createVoiceRuntime(env) {
  const {RTCPeerConnection, MediaStream, mediaDevices, AudioContext, audio} = env;
  let peer = null, channel = null, input = null, incoming = null, context = null;
  let answered = false, closed = false, muted = true, suppressed = true, failure = null;
  let inputMeter = null, outputMeter = null, readyResolve, readyReject;
  const ready = new Promise((resolve, reject) => { readyResolve = resolve; readyReject = reject; });
  ready.catch(() => {});
  function check() { if (failure) throw new Error(failure); }
  function meter(stream) {
    const source = context.createMediaStreamSource(stream);
    const analyser = context.createAnalyser();
    analyser.fftSize = 512;
    source.connect(analyser);
    return {source, analyser, samples: new Float32Array(512)};
  }
  function clearMeter(value) { if (value) { value.source.disconnect(); value.analyser.disconnect(); } }
  function peak(value, enabled) {
    if (!value || !enabled) return 0;
    value.analyser.getFloatTimeDomainData(value.samples);
    let result = 0;
    for (const sample of value.samples) result = Math.max(result, Math.abs(sample));
    return Math.round(Math.min(1, result) * 65535);
  }
  async function close() {
    if (closed) return;
    closed = true; muted = suppressed = true;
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
    if (kind === 'hello') return {type: 'ready'};
    if (kind === 'initializeRuntime') return {type: 'runtimeReady'};
    if (kind === 'listDevices') {
      if (!['input', 'output'].includes(message.kind)) throw new Error('invalid device kind');
      return {type: 'deviceList', devices: [{name: 'Default', channels: 1, isDefault: true}]};
    }
    if (kind === 'startTransport') {
      if (peer || closed) throw new Error('invalid transport state');
      peer = new RTCPeerConnection({iceServers: []});
      peer.addTransceiver('audio', {direction: 'sendrecv'});
      channel = peer.createDataChannel('oai-events');
      channel.onopen = () => readyResolve();
      channel.onclose = () => { if (!closed) { failure = 'data channel closed'; readyReject(new Error(failure)); } };
      peer.ondatachannel = event => event.channel.close();
      peer.ontrack = event => {
        // A track that arrives after close must never restart playback.
        if (event.track.kind !== 'audio' || closed) return;
        incoming = new MediaStream([event.track]);
        audio.srcObject = incoming;
        audio.muted = suppressed;
        audio.play().catch(() => { failure = 'speaker playback unavailable'; });
        if (context) { clearMeter(outputMeter); outputMeter = meter(incoming); }
      };
      peer.onconnectionstatechange = () => {
        if (!closed && peer.connectionState === 'failed') failure = 'transport failed';
      };
      await peer.setLocalDescription(await peer.createOffer());
      if (peer.iceGatheringState !== 'complete') {
        await new Promise((resolve, reject) => {
          const timer = setTimeout(() => { peer.removeEventListener('icegatheringstatechange', changed); reject(new Error('ICE gathering timeout')); }, 10000);
          function changed() { if (peer.iceGatheringState === 'complete') { clearTimeout(timer); peer.removeEventListener('icegatheringstatechange', changed); resolve(); } }
          peer.addEventListener('icegatheringstatechange', changed);
          changed();
        });
      }
      return {type: 'offer', sdp: peer.localDescription.sdp};
    }
    if (kind === 'applyAnswer') {
      if (!peer || answered || typeof message.sdp !== 'string' || message.sdp.length > 65536) throw new Error('invalid answer');
      await peer.setRemoteDescription({type: 'answer', sdp: message.sdp});
      let timer;
      const result = await Promise.race([ready.then(() => true), new Promise(resolve => { timer = setTimeout(() => resolve(false), 20000); })]);
      clearTimeout(timer);
      if (!result) return {type: 'transportTimedOut'};
      answered = true;
      return {type: 'transportReady'};
    }
    if (kind === 'openDevices') {
      if (!answered || input || closed) throw new Error('invalid device state');
      const selection = message.selection || {};
      if (selection.channel != null && (selection.channel.length !== 1 || selection.channel[0] !== 1)) throw new Error('browser capture supports mono only');
      input = await mediaDevices.getUserMedia({audio: {channelCount: 1, echoCancellation: true,
        noiseSuppression: true, autoGainControl: true}, video: false});
      const track = input.getAudioTracks()[0];
      track.enabled = false;
      track.onended = () => { if (!closed) failure = 'microphone ended'; };
      const transceiver = peer.getTransceivers().find(t => t.receiver.track.kind === 'audio');
      await transceiver.sender.replaceTrack(track);
      context = new AudioContext();
      await context.resume();
      inputMeter = meter(input);
      if (incoming) outputMeter = meter(incoming);
      audio.muted = true;
      if (incoming) await audio.play();
      return {type: 'devicesOpened'};
    }
    if (kind === 'setAudioControls') {
      if (!input || closed) throw new Error('devices not open');
      const c = message.controls || {};
      if (typeof c.microphoneMuted !== 'boolean' || typeof c.speakerSuppressed !== 'boolean') throw new Error('invalid controls');
      muted = c.microphoneMuted; suppressed = c.speakerSuppressed;
      input.getAudioTracks().forEach(track => { track.enabled = !muted; });
      audio.muted = suppressed;
      return {type: 'audioControlsApplied'};
    }
    if (kind === 'inspectAudio') return {type: 'audioState', state: {microphonePeak: peak(inputMeter, !muted), speakerPeak: peak(outputMeter, !suppressed)}};
    if (kind === 'close') { await close(); return {type: 'closed'}; }
    throw new Error('unknown request');
  }
  return {handle, close, get closed() { return closed; }};
}

// One relay connection; each Codex voice session is a numbered runtime and replies carry that number,
// so a reply for an ended session is dropped by the relay instead of reaching a newer one.
function connectPhoneVoice(env, url, token, onStatus) {
  const socket = new env.WebSocket(url);
  let session = null, runtime = null;
  socket.onopen = () => { socket.send(JSON.stringify({type: 'auth', token})); onStatus('connecting'); };
  socket.onclose = () => { if (runtime) runtime.close(); runtime = null; onStatus('disconnected'); };
  socket.onmessage = async event => {
    const message = JSON.parse(event.data);
    if (message.type === 'attached') { onStatus('ready'); return; }
    if (typeof message.session !== 'number' || !message.request) return;
    if (message.session !== session) {
      if (runtime) await runtime.close();
      session = message.session;
      runtime = createVoiceRuntime(env);
    }
    const current = runtime;
    let response;
    try { response = await current.handle(message.request); } catch (error) { response = {type: 'error', message: String(error.message || error).slice(0, 200)}; }
    onStatus(current.closed ? 'ready' : 'in voice');
    if (socket.readyState === env.WebSocket.OPEN) socket.send(JSON.stringify({session: message.session, response}));
  };
  return socket;
}

if (typeof module !== 'undefined') module.exports = {createVoiceRuntime, connectPhoneVoice};
