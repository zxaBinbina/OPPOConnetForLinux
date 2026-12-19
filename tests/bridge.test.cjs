'use strict';

const {test} = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const {BridgeClient} = require('../src/bridge-client.cjs');

function client() {
  return new BridgeClient({command: process.execPath, args: [
    path.join(__dirname, '..', 'src', 'rpc-worker.cjs'),
    path.join(__dirname, 'fixtures', 'native-bridge.cjs'),
  ], timeout: 1500});
}

test('stdio bridge preserves Unicode, buffers, bigint and undefined while ignoring native logs', async t => {
  const bridge = client(); t.after(() => bridge.close());
  const value = {text: '中文路径/笔记\n"quoted"', buffer: Buffer.from([0, 255, 1]), id: 12345678901234567890n, missing: undefined};
  const response = await bridge.request('echo', [value]).result;
  assert.deepEqual(response, value);
});

test('callback events survive the native function returning and can be explicitly released', async t => {
  const bridge = client(); t.after(() => bridge.close());
  const events = [];
  let done;
  const completed = new Promise(resolve => {done = resolve;});
  const call = bridge.request('callbacks', ['手机', (...args) => {events.push(args); if (events.length === 2) done();}]);
  assert.equal(await call.result, 'started');
  await completed;
  assert.deepEqual(events, [['first', '手机'], ['second', '手机']]);
  call.release();
  assert.equal(bridge.callbacks.has(call.id), false);
});

test('missing exports and native errors are reported without breaking later requests', async t => {
  const bridge = client(); t.after(() => bridge.close());
  await assert.rejects(bridge.request('missing', []).result, /unavailable/);
  await assert.rejects(bridge.request('reject', []).result, error => error.code === 'NATIVE_FAILURE');
  assert.equal(await bridge.request('echo', ['still alive']).result, 'still alive');
});

test('worker exit rejects all outstanding requests', async t => {
  const bridge = client(); t.after(() => bridge.close());
  await bridge.ready;
  const waiting = bridge.request('never', []).result;
  const exits = bridge.request('terminate', []).result;
  const results = await Promise.allSettled([waiting, exits]);
  assert(results.every(result => result.status === 'rejected'));
  assert.equal(bridge.pending.size, 0);
});

test('timed out requests release callback references', async t => {
  const bridge = client(); t.after(() => bridge.close());
  await bridge.ready;
  bridge.timeout = 30;
  const call = bridge.request('never', [() => {}]);
  await assert.rejects(call.result, /timed out/);
  assert.equal(bridge.callbacks.has(call.id), false);
});
