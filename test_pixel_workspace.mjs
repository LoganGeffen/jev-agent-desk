import assert from 'node:assert/strict';
import test from 'node:test';
import {createRequire} from 'node:module';
const {PixelState} = createRequire(import.meta.url)('./pixel-workspace.js');
const pane = {id: '%a', identity: 'original', agent: true, thread_id: 'a', command: 'codex'};

test('pixel statuses use pane evidence and keep missing, unresolved and offline distinct', () => {
  for (const state of ['working', 'ready', 'needs_you', 'idle', 'stopped', 'failed', 'unknown']) {
    assert.equal(PixelState.status({...pane, state}), state);
    assert.equal(PixelState.status({...pane, state}, false), 'offline');
  }
  assert.equal(PixelState.status(pane), 'unknown');
  assert.equal(PixelState.status({...pane, state: null}), 'unknown');
  assert.equal(PixelState.status({...pane, state: 'complete'}), 'unknown');
  assert.equal(PixelState.status({...pane, state: 'ready', activity: {state: 'unknown'}}), 'unknown');
  assert.equal(PixelState.status({...pane, agent: false}), 'unresolved');
  assert.equal(PixelState.status({...pane, thread_id: null}), 'unresolved');
  assert.equal(PixelState.status({...pane, agent: false, command: 'bash'}), 'terminal');
});

test('seat order survives activity changes, source reordering and identity replacement', () => {
  const order = new Map();
  const a = {id: '@a', workspace_id: 'wa', panes: [{...pane}]};
  const b = {id: '@b', workspace_id: 'wb', panes: [{...pane, id: '%b'}]};
  const first = PixelState.seats({tabs: [a, b]}, order);
  a.panes[0].identity = 'replacement';
  a.panes[0].state = 'working';
  const second = PixelState.seats({tabs: [b, a]}, order);
  assert.deepEqual(second.map(x => [x.key, x.slot]), first.map(x => [x.key, x.slot]));
  assert.equal(PixelState.matches({tabs: [a, b]}, {tab: '@a', pane: '%a', identity: 'original'}), false);
  assert.equal(PixelState.matches({tabs: [a, b]}, {tab: '@a', pane: '%a', identity: 'replacement'}), true);
  assert.equal(PixelState.matches({tabs: [a, b]}, {tab: '@a', pane: '%b', identity: 'replacement'}), false);
  assert.notEqual(PixelState.hue('original'), PixelState.hue('replacement'));
});
