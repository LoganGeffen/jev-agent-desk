import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const html = readFileSync(new URL('./index.html', import.meta.url), 'utf8');
const submit = html.slice(html.indexOf('    async function submitRequest'), html.indexOf("    $('tabs-toggle').onclick"));
const router = html.slice(html.indexOf('    async function submitInput'), html.indexOf("    $('tabs-toggle').onclick"));
const tick = () => new Promise(resolve => setImmediate(resolve));
function setup(fetch, refresh = () => new Promise(() => {})) {
  const elements = new Map(['transcript', 'result'].map(id => [id, {}]));
  const records = new Map();
  const restored = [];
  const context = vm.createContext({
    $, fetch, refresh, AbortController, setTimeout, clearTimeout,
    readJSONStream: response => response.json(),
    retainSpeech(record) { records.set(record.id, {...records.get(record.id), ...record}); }, requestOutcome: result => result.error || result.action,
 crypto: {randomUUID: () => Math.random().toString()},
    voice: {stopReadback() { return 1; }, speak() {}, restoreDraft(...args) { restored.push(args); return true; }},
    currentState: null, attentionTarget: null, paneViews: new Map(),
    retainOutcome(id, result) { context.retainSpeech({id, status: result.error || result.action, delivery: result.delivery}); },
    targetName: () => 'fixture',
  });
  function $(id) { return elements.get(id); }
  vm.runInContext(`let submitting = false; let pendingRequest = null;
    function setSubmitting(value) { submitting = value; }
    function showError(error) { $('result').textContent = error.message; }
    ${submit}
    globalThis.submit = submitRequest;
    globalThis.busy = () => submitting;
    globalThis.complete = event => pendingRequest.resolve(event);
  `, context);
  return {context, elements, records, restored};
}
const success = {timestamp: 'fixture', outcome: 'ok', action: 'no_action'};

test('completed POST releases busy state even when follow-up refresh never returns', async () => {
  let calls = 0;
  const s = setup(async () => { calls++; return {ok: true, json: async () => success}; });
  await s.context.submit('first');
  assert.equal(s.context.busy(), false);
  await s.context.submit('second');
  assert.equal(calls, 2);
});

test('poll completion releases busy state when POST response is lost', async () => {
  let signal;
  const s = setup((url, options) => { signal = options.signal; return new Promise(() => {}); });
  const request = s.context.submit('first');
  assert.equal(s.context.busy(), true);
  s.context.complete(success);
  await request;
  assert.equal(s.context.busy(), false);
  assert.equal(signal.aborted, true);
});

test('poll recovery completes partially streamed observer audio without replay or a second rewrite', async () => {
  const s = setup(async () => ({ok: true}));
  const audio = [];
  const player = {write: text => audio.push(text), end: () => audio.push('END'), stop() {}};
  s.context.voice = {generation: 1, capture: {ready: true}, stopReadback: () => 1,
    beginReadback: () => player, presentReply() {}, status() {}, speakReply() { throw new Error('Unexpected rewrite'); }};
  s.context.readJSONStream = (response, onText) => { onText('First. '); return new Promise(() => {}); };
  const request = s.context.submit('What is it doing?');
  await tick();
  assert.deepEqual(audio, ['First. ']);
  s.context.complete({...success, action: 'ask_session', output: 'First. Last.'});
  await request;
  assert.deepEqual(audio, ['First. ', 'Last.', 'END']);
});

test('provider error is displayed and busy clears without waiting for refresh', async () => {
  const s = setup(async () => ({ok: false, json: async () => ({timestamp: 'fixture', outcome: 'error', error: 'TypeSafe HTTP 503'})}));
  await s.context.submit('first');
  assert.equal(s.context.busy(), false);
  assert.equal(s.elements.get('result').textContent, 'TypeSafe HTTP 503');
});

test('HTML gateway failure preserves exact words and target without retrying or restoring an unsafe draft', async () => {
  let calls = 0;
  const s = setup(async () => {
    calls++;
    return new Response('<!DOCTYPE html><title>Gateway unavailable</title>',
      {status: 502, headers: {'content-type': 'text/html'}});
  });
  vm.runInContext(readFileSync(new URL('./readback.js', import.meta.url), 'utf8'), s.context);
  const target = {tab: '@dna', pane: '%dna', identity: 'dna-conversation'};
  const words = 'Please work on the transcript and audios for lessons 2/3.';
  await s.context.submit(words, target);
  const record = [...s.records.values()][0];
  assert.equal(record.text, words);
  assert.equal(record.target, target);
  assert.match(record.status, /Outcome unknown.*HTTP 502.*saved in History.*not retried/);
  assert.equal(s.elements.get('result').textContent, record.status);
  assert.equal(s.context.busy(), false);
  assert.equal(calls, 1);
  assert.deepEqual(s.restored, []);
});

test('unfinished request still prevents concurrent dispatch', async () => {
  let calls = 0;
  const s = setup(() => { calls++; return new Promise(() => {}); });
  const first = s.context.submit('first');
  await s.context.submit('second');
  assert.match(s.elements.get('result').textContent, /saved, but were not sent/);
  assert.equal(calls, 1);
  s.context.complete(success);
  await first;
  await tick();
});


test('deadline releases local busy state without declaring non-delivery or retrying', async () => {
  let calls = 0;
  const s = setup(() => { calls++; return new Promise(() => {}); });
  s.context.setTimeout = callback => setTimeout(callback, 5);
  await s.context.submit('first');
  assert.equal(s.context.busy(), false);
  assert.equal(calls, 1);
  const record = [...s.records.values()][0];
  assert.equal(record.text, 'first');
  assert.match(record.status, /Outcome unknown/);
  assert.doesNotMatch(record.status, /Nothing was sent/);
});

test('only confirmed not-attempted failures restore exact words and captured recipient', async () => {
  for (const delivery of ['not_attempted', 'submitted', 'uncertain', undefined]) {
    const s = setup(async () => ({ok: true, json: async () => ({timestamp: 'fixture', action: 'send_message', outcome: 'error', error: 'Recipient unavailable', delivery})}));
    const target = {tab: '@fixture', pane: '%fixture', identity: 'original-conversation'};
    await s.context.submit('Original words.', target);
    assert.equal(s.restored.length, delivery === 'not_attempted' ? 1 : 0);
    if (delivery === 'not_attempted') assert.deepEqual(s.restored[0], ['Original words.', target, 'Recipient unavailable', null]);
  }
});


test('typing and speech submit identical words and captured context through request receipts', async () => {
  const payloads = [];
  const s = setup(async (url, options) => {
    assert.equal(url, '/api/request');
    payloads.push(JSON.parse(options.body));
    return {ok: true, json: async () => ({...success, action: 'send_message', delivery: 'submitted'})};
  });
  const target = {tab: '@a', pane: '%a', identity: 'conversation-a'};
  for (const source of ['typed', 'voice']) await s.context.submit('Exact words.\nSecond line.', target, source);
  assert.equal(payloads.length, 2);
  assert.deepEqual(payloads.map(p => p.source), ['typed', 'voice']);
  for (const payload of payloads) {
    assert.equal(payload.request, 'Exact words.\nSecond line.');
    assert.deepEqual(payload.capture_target, target);
    assert.ok(payload.request_id);
  }
  assert.notEqual(payloads[0].request_id, payloads[1].request_id);
});

test('stale attention references speak the recovery instruction without opening a blocking draft', async () => {
  const event = {timestamp: 'fixture', outcome: 'error', action: 'read_recommended',
    delivery: 'not_attempted', error: 'That recommendation changed. Ask what is next again.'};
  const s = setup(async () => ({ok: false, json: async () => event}));
  const spoken = [];
  s.context.voice.speak = text => spoken.push(text);
  await s.context.submit('Read it');
  assert.deepEqual(s.restored, []);
  assert.equal(spoken[0], event.error);
  assert.equal(s.context.busy(), false);
});

function routerSetup(mode) {
  const fetched = [], jarvisCalls = [], cancelled = [];
  const context = vm.createContext({
    fetch: async (url, options) => { fetched.push({url, body: JSON.parse(options.body)}); return {ok: true, json: async () => success}; },
    AbortController, setTimeout, clearTimeout, readJSONStream: response => response.json(),
    crypto: {randomUUID: () => 'id'}, retainSpeech() {}, requestOutcome: () => 'ok', retainOutcome() {}, targetName: () => 'fixture',
    refresh: () => new Promise(() => {}), currentState: null, attentionTarget: null, $: () => ({}),
    voice: {stopReadback: () => 1, speak() {}},
    jarvis: {subjectFor: target => target, submit: async (...args) => { jarvisCalls.push(args); },
      supersedeForDirect: async () => { cancelled.push(true); }},
  });
  vm.runInContext(`let inputMode = ${JSON.stringify(mode)}; let submitting = false; let pendingRequest = null;
    function setSubmitting(value) { submitting = value; }
    function showError() {}
    ${router}
    globalThis.submitInput = submitInput;
  `, context);
  return {context, fetched, jarvisCalls, cancelled};
}

test('default mode sends natural-language input to Jarvis and never to the direct request endpoint', async () => {
  const s = routerSetup('jarvis');
  const target = {tab: '@a', pane: '%a', identity: 'x'};
  await s.context.submitInput('Ask Dog Data about it', target, 'typed');
  assert.deepEqual(JSON.parse(JSON.stringify(s.jarvisCalls)), [['Ask Dog Data about it', 'typed', {subject: target}]]);
  assert.deepEqual(s.fetched, []);
  assert.deepEqual(s.cancelled, []);
});

test('explicit direct mode keeps the old request endpoint with the captured identity and cancels pending Jarvis inference', async () => {
  const s = routerSetup('direct');
  const target = {tab: '@a', pane: '%a', identity: 'conversation-a'};
  await s.context.submitInput('Exact words.', target, 'voice');
  assert.deepEqual(s.jarvisCalls, []);
  assert.equal(s.fetched.length, 1);
  assert.equal(s.fetched[0].url, '/api/request');
  assert.equal(s.fetched[0].body.request, 'Exact words.');
  assert.deepEqual(s.fetched[0].body.capture_target, target);
  assert.deepEqual(s.cancelled, [true]);
});
