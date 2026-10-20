import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('index.html', import.meta.url), 'utf8');
const refresh = source.slice(source.indexOf('    async function refresh()'), source.indexOf('    async function poll()'));

for (const stall of ['headers', 'body']) {
  test(`status polling recovers after stalled ${stall}`, async () => {
    let expire, signal, recovered = false, cleared = 0;
    const rendered = [];
    const context = vm.createContext({AbortController, deviceView: {generation: 0, query: ''},
      refreshSequence: 0, appliedRefresh: 0,
      setTimeout: (fn, ms) => { assert.equal(ms, 8000); expire = fn; return 1; },
      clearTimeout: () => cleared++, render: state => rendered.push(state),
      fetch: async (url, options) => {
        assert.equal(url, '/api/state');
        signal = options.signal;
        if (recovered) return {ok: true, json: async () => ({tabs: ['Todo']})};
        const pending = () => new Promise((resolve, reject) => signal.addEventListener('abort', () => reject(new Error('timeout'))));
        return stall === 'headers' ? pending() : {ok: true, json: pending};
      }});
    vm.runInContext(refresh, context);
    const pending = vm.runInContext('refresh()', context);
    await new Promise(resolve => setImmediate(resolve));
    const rejected = assert.rejects(pending, /timeout/);
    expire();
    await rejected;
    assert.equal(signal.aborted, true);
    recovered = true;
    await vm.runInContext('refresh()', context);
    assert.equal(rendered.length, 1);
    assert.equal(cleared, 2);
  });
}

test('phone foreground and network recovery trigger reads without replaying sends', () => {
  const handlers = {};
  let reads = 0;
  const document = {visibilityState: 'hidden', addEventListener: (name, callback) => handlers[name] = callback};
  const context = vm.createContext({document, window: {addEventListener: document.addEventListener},
    refresh: async () => { reads++; }, jarvis: {refresh: async () => { reads++; }}});
  vm.runInContext(source.slice(source.indexOf('    function resumeConnection()'), source.indexOf('    function setSubmitting')), context);
  handlers.visibilitychange();
  assert.equal(reads, 0);
  document.visibilityState = 'visible';
  for (const event of ['visibilitychange', 'online', 'pageshow']) handlers[event]();
  assert.equal(reads, 6);
});

test('Jarvis status timeout releases the next poll', async () => {
  let expire, recovered = false;
  const context = vm.createContext({AbortController,
    setTimeout: (fn, ms) => { assert.equal(ms, 8000); expire = fn; return 1; }, clearTimeout: () => {},
    fetch: async (url, {signal}) => {
      if (!recovered) return new Promise((resolve, reject) => signal.addEventListener('abort', () => reject(new Error('timeout'))));
      return {ok: true, status: 200, json: async () => ({session_id: 'fresh', revision: 1, turns: {}, requests: {}, playbacks: {}})};
    }});
  vm.runInContext(readFileSync(new URL('jarvis.js', import.meta.url), 'utf8') + '\nconst client = new JarvisClient({fetch});', context);
  const pending = vm.runInContext('client.refresh()', context);
  const rejected = assert.rejects(pending, /timeout/);
  expire();
  await rejected;
  recovered = true;
  assert.equal(await vm.runInContext('client.refresh()', context), true);
  assert.equal(vm.runInContext('client.sessionId', context), 'fresh');
});
