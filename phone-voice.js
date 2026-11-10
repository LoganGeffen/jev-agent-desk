function createPhoneMedia(env) {
  let stream = null, context = null, generation = 0, activating = false;
  async function activate() {
    if (stream || activating) throw new Error('media already activated');
    if (!env.userGesture()) throw new Error('user gesture required');
    activating = true;
    const current = ++generation;
    const nextContext = new env.AudioContext();
    context = nextContext;
    try {
      const resumed = nextContext.resume();
      const captured = env.mediaDevices.getUserMedia({audio: {channelCount: 1, echoCancellation: true,
        noiseSuppression: true, autoGainControl: true}, video: false});
      // Observe resume rejection immediately while the permission prompt remains pending.
      const resumeResult = resumed.then(() => null, error => error);
      const next = await captured;
      next.getTracks().forEach(track => { track.enabled = false; });
      if (generation !== current) {
        next.getTracks().forEach(track => track.stop());
        throw new Error('activation cancelled');
      }
      stream = next;
      stream.getTracks().forEach(track => { track.onended = () => release(); });
      const resumeError = await resumeResult;
      if (generation !== current) throw new Error('activation cancelled');
      if (resumeError) throw resumeError;
      if (context.state !== 'running') throw new Error('audio activation requires gesture');
      return acquire();
    } catch (error) {
      if (generation === current) await release();
      throw error;
    } finally { if (generation === current) activating = false; }
  }
  function acquire() {
    if (!stream || !context || context.state !== 'running' ||
        stream.getAudioTracks().some(track => track.readyState === 'ended')) throw new Error('media activation required');
    return {stream, context};
  }
  function mute() { if (stream) stream.getTracks().forEach(track => { track.enabled = false; }); }
  async function release() {
    ++generation; activating = false;
    const oldContext = context; context = null;
    if (stream) stream.getTracks().forEach(track => { track.onended = null; track.enabled = false; track.stop(); });
    stream = null;
    env.audio.muted = true; env.audio.pause(); env.audio.srcObject = null;
    if (oldContext) await oldContext.close();
  }
  return {activate, acquire, mute, release};
}

function createVoiceRuntime(env, media) {
  const {RTCPeerConnection, MediaStream, audio} = env;
  let peer = null, channel = null, input = null, incoming = null, context = null;
  let answered = false, closed = false, muted = true, suppressed = true, failure = null;
  let held = false, playbackMuted = false;
  let inputMeter = null, outputMeter = null, readyResolve, readyReject;
  const ready = new Promise((resolve, reject) => { readyResolve = resolve; readyReject = reject; });
  ready.catch(() => {});
  function check() { if (closed) throw new Error('session closed'); if (failure) throw new Error(failure); }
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
  function applyControls() {
    if (input) input.getAudioTracks().forEach(track => { track.enabled = !closed && !muted && held; });
    audio.muted = closed || suppressed || playbackMuted;
  }
  function setTalking(value) {
    if (closed) return false;
    held = value === true && !closed && !!input && !muted;
    applyControls();
    return held;
  }
  function setPlaybackMuted(value) { if (closed) return; playbackMuted = value === true; applyControls(); }
  async function close() {
    if (closed) return;
    held = false;
    closed = true; muted = suppressed = true;
    audio.muted = true;
    media.mute();
    if (peer) peer.close();
    audio.srcObject = null;
    audio.pause();
    clearMeter(inputMeter); clearMeter(outputMeter);
    readyReject(new Error('session closed'));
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
      channel.onclose = () => { if (!closed) { failure = 'data channel closed'; close(); } };
      peer.ondatachannel = event => event.channel.close();
      peer.ontrack = event => {
        // A track that arrives after close must never restart playback.
        if (event.track.kind !== 'audio' || closed) return;
        incoming = new MediaStream([event.track]);
        audio.srcObject = incoming;
        audio.muted = suppressed || playbackMuted;
        audio.play().catch(() => { if (!closed) failure = 'speaker playback unavailable'; });
        if (context) { clearMeter(outputMeter); outputMeter = meter(incoming); }
      };
      peer.onconnectionstatechange = () => {
        if (!closed && ['failed', 'disconnected', 'closed'].includes(peer.connectionState)) { failure = 'transport failed'; close(); }
      };
      const offer = await peer.createOffer(); check();
      await peer.setLocalDescription(offer); check();
      if (peer.iceGatheringState !== 'complete') {
        await new Promise((resolve, reject) => {
          const timer = setTimeout(() => { peer.removeEventListener('icegatheringstatechange', changed); reject(new Error('ICE gathering timeout')); }, 10000);
          function changed() { if (peer.iceGatheringState === 'complete') { clearTimeout(timer); peer.removeEventListener('icegatheringstatechange', changed); resolve(); } }
          peer.addEventListener('icegatheringstatechange', changed);
          changed();
        });
      }
      check();
      return {type: 'offer', sdp: peer.localDescription.sdp};
    }
    if (kind === 'applyAnswer') {
      if (!peer || answered || typeof message.sdp !== 'string' || message.sdp.length > 65536) throw new Error('invalid answer');
      await peer.setRemoteDescription({type: 'answer', sdp: message.sdp}); check();
      let timer;
      let result;
      try { result = await Promise.race([ready.then(() => true), new Promise(resolve => { timer = setTimeout(() => resolve(false), 20000); })]); }
      finally { clearTimeout(timer); }
      check();
      if (!result) return {type: 'transportTimedOut'};
      answered = true;
      return {type: 'transportReady'};
    }
    if (kind === 'openDevices') {
      if (!answered || input || closed) throw new Error('invalid device state');
      const selection = message.selection || {};
      if (selection.channel != null && (selection.channel.length !== 1 || selection.channel[0] !== 1)) throw new Error('browser capture supports mono only');
      const devices = media.acquire();
      input = devices.stream; context = devices.context;
      const track = input.getAudioTracks()[0];
      track.enabled = false;
      const transceiver = peer.getTransceivers().find(t => t.receiver.track.kind === 'audio');
      await transceiver.sender.replaceTrack(track); check();
      media.acquire();
      inputMeter = meter(input);
      if (incoming) outputMeter = meter(incoming);
      audio.muted = true;
      if (incoming) { await audio.play(); check(); }
      return {type: 'devicesOpened'};
    }
    if (kind === 'setAudioControls') {
      if (!input || closed) throw new Error('devices not open');
      media.acquire();
      const c = message.controls || {};
      if (typeof c.microphoneMuted !== 'boolean' || typeof c.speakerSuppressed !== 'boolean') throw new Error('invalid controls');
      muted = c.microphoneMuted; suppressed = c.speakerSuppressed;
      if (muted) held = false;
      applyControls();
      return {type: 'audioControlsApplied'};
    }
    if (kind === 'inspectAudio') {
      if (input) media.acquire();
      return {type: 'audioState', state: {microphonePeak: peak(inputMeter, !muted && held), speakerPeak: peak(outputMeter, !suppressed && !playbackMuted)}};
    }
    if (kind === 'close') { await close(); return {type: 'closed'}; }
    throw new Error('unknown request');
  }
  return {handle, close, setTalking, setPlaybackMuted, get closed() { return closed; }};
}

function connectPhoneVoice(env, url, token, onStatus, media) {
  const socket = new env.WebSocket(url);
  let session = 0, requestId = 0, runtime = null, disconnected = false, playbackMuted = false;
  socket.setTalking = held => !disconnected && !!runtime && runtime.setTalking(held);
  socket.setPlaybackMuted = muted => {
    playbackMuted = muted === true;
    if (runtime) runtime.setPlaybackMuted(playbackMuted);
  };
  socket.onopen = () => { socket.send(JSON.stringify({type: 'auth', token})); onStatus('pairing'); };
  socket.onclose = () => {
    disconnected = true;
    if (runtime) runtime.close(); runtime = null;
    media.release(); onStatus('disconnected; activate to reconnect');
  };
  socket.onmessage = async event => {
    if (disconnected) return;
    let message;
    try { message = JSON.parse(event.data); } catch { socket.close(); return; }
    if (message.type === 'attached') { onStatus('paired; waiting for session'); return; }
    if (!Number.isSafeInteger(message.session) || message.session < session ||
        !Number.isSafeInteger(message.requestId) || message.requestId < 1 || !message.request) return;
    if (message.session > session) {
      if (runtime) runtime.close();
      session = message.session; requestId = 0;
      runtime = createVoiceRuntime(env, media);
      runtime.setPlaybackMuted(playbackMuted);
      onStatus('session changed; hold again to talk');
    }
    if (!runtime || message.requestId <= requestId) return;
    requestId = message.requestId;
    const current = runtime;
    let response;
    try { response = await current.handle(message.request); }
    catch (error) { response = {type: 'error', message: String(error.message || error).slice(0, 200)}; }
    if (disconnected || current !== runtime || message.session !== session || message.requestId !== requestId) return;
    const statuses = {ready: 'session connected', runtimeReady: 'session initialized', offer: 'connecting media',
      transportReady: 'transport connected; opening devices', devicesOpened: 'devices configured; awaiting controls',
      audioControlsApplied: 'media controls applied', transportTimedOut: 'transport timed out',
      closed: 'paired; waiting for session', error: 'media unavailable; activation may be required'};
    if (statuses[response.type]) onStatus(statuses[response.type]);
    if (socket.readyState === env.WebSocket.OPEN) socket.send(JSON.stringify({session, requestId, response}));
  };
  return socket;
}

function bindPhoneControls(talk, playback, page, window, connection) {
  let pointer = null, keyboard = false, playbackMuted = false;
  function release() {
    pointer = null; keyboard = false;
    connection()?.setTalking(false);
    talk.setAttribute('aria-pressed', 'false');
  }
  function press() {
    talk.setAttribute('aria-pressed', String(connection()?.setTalking(true) === true));
  }
  talk.addEventListener('pointerdown', event => {
    if (event.button !== 0 || pointer !== null || keyboard) return;
    event.preventDefault();
    pointer = event.pointerId;
    talk.setPointerCapture(pointer);
    press();
  });
  for (const name of ['pointerup', 'pointercancel', 'lostpointercapture']) {
    talk.addEventListener(name, event => { if (event.pointerId === pointer) release(); });
  }
  talk.addEventListener('keydown', event => {
    if (event.code !== 'Space' && event.code !== 'Enter') return;
    event.preventDefault();
    if (event.repeat || keyboard || pointer !== null) return;
    keyboard = true; press();
  });
  talk.addEventListener('keyup', event => {
    if (event.code === 'Space' || event.code === 'Enter') { event.preventDefault(); release(); }
  });
  talk.addEventListener('blur', release);
  window.addEventListener('blur', release);
  window.addEventListener('pagehide', release);
  page.addEventListener('visibilitychange', () => { if (page.hidden) release(); });
  playback.addEventListener('click', () => {
    playbackMuted = !playbackMuted;
    connection()?.setPlaybackMuted(playbackMuted);
    playback.textContent = playbackMuted ? 'Resume sound' : 'Mute sound';
    playback.setAttribute('aria-pressed', String(playbackMuted));
  });
  return {release, sync: () => connection()?.setPlaybackMuted(playbackMuted)};
}

if (typeof module !== 'undefined') module.exports = {createPhoneMedia, createVoiceRuntime, connectPhoneVoice, bindPhoneControls};
