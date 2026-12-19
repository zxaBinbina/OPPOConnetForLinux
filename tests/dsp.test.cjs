'use strict';

const {test} = require('node:test');
const assert = require('node:assert/strict');
const {DspClient, TOPICS, parseDatabusEvent} = require('../src/dsp-client.cjs');
const {LinuxDesktop} = require('../src/linux-desktop.cjs');

function transport() {
  const requests = [];
  return {requests, async http(options) {requests.push(options); return {statusCode: 200, body: {status: 200, data: 'unchanged'}};}};
}

test('registration encodes Unicode JSON in the original scope/params request format', async () => {
  const wire = transport();
  const dsp = new DspClient(wire);
  await dsp.registerApp('O+Connect 中文');
  const url = new URL(wire.requests[0].path, 'http://local');
  assert.equal(url.pathname, '/register_app');
  assert.equal(url.searchParams.get('scope'), '1');
  const raw = wire.requests[0].path.split('&params=')[1];
  assert.deepEqual(JSON.parse(Buffer.from(raw, 'base64').toString('utf8')), {app_name: 'O+Connect 中文'});
});

test('remote device queries use the raw id; local-IP queries use base64 as in the package', async () => {
  const wire = transport(); const dsp = new DspClient(wire);
  const id = 'phone+one&two';
  await dsp.remoteDevice(id); await dsp.localIp(id);
  assert.equal(new URL(wire.requests[0].path, 'http://local').searchParams.get('params'), id);
  assert.equal(Buffer.from(wire.requests[1].path.split('&params=')[1], 'base64').toString(), id);
});

test('publishing requires registration and explicit target devices in multi-device sessions', async () => {
  const wire = transport(); const dsp = new DspClient(wire);
  assert.throws(() => dsp.publish(TOPICS.main, {}, ['phone']), /registered/);
  dsp.setAppId(7);
  assert.throws(() => dsp.publish(TOPICS.main, {}, []), /target/);
  assert.throws(() => dsp.publish(TOPICS.main, {}, ['']), /device id/);
  const message = {key: 'clipboard_data', value: '中文\n'};
  await dsp.publish(TOPICS.main, message, ['phone', 'tablet', 'phone']);
  assert.equal(wire.requests[0].path, '/publish_message_to_device?scope=1');
  assert.deepEqual(wire.requests[0].body.device_ids, ['phone', 'tablet']);
  assert.deepEqual(JSON.parse(wire.requests[0].body.msg), message);
});

test('topic setup preserves the original notification publisher/subscriber naming', async () => {
  const wire = transport(); const dsp = new DspClient(wire); dsp.setAppId(8);
  await dsp.configureTopics();
  const decoded = wire.requests.map(request => {
    const url = new URL(request.path, 'http://local');
    return {action: url.pathname, ...JSON.parse(Buffer.from(request.path.split('&params=')[1], 'base64').toString())};
  });
  assert.deepEqual(decoded.map(item => [item.action, item.topic_name]), [
    ['/create_publisher', TOPICS.main], ['/create_subscribe', TOPICS.main],
    ['/create_publisher', 'Oplus_HeySynergy_PcConnect_SyncNotification_Subscriber'],
    ['/create_subscribe', 'Oplus_HeySynergy_PcConnect_SyncNotification_Publisher'],
  ]);
});

test('invalid nested topic JSON and HTTP failures remain visible to the caller', async () => {
  assert.throws(() => parseDatabusEvent('{"event":"on_topic_received","topic_message":"{broken"}'), SyntaxError);
  const event = parseDatabusEvent({event: 'on_topic_received', topic_message: '{"key":"batteryInfo","value":"42"}'});
  assert.equal(event.message.key, 'batteryInfo');
  const dsp = new DspClient({async http() {return {statusCode: 503, body: {}};}});
  await assert.rejects(dsp.localDevice(), /503/);
});

test('Linux notifications pass user text as arguments and reject invalid server ids', async () => {
  let actual;
  const desktop = new LinuxDesktop({executeCommand: async (...args) => {actual = args; return {stdout: '42\n'};}});
  assert.equal(await desktop.notify('--title', '中文\n"quote"'), 42);
  assert.equal(actual[0], 'notify-send');
  assert.deepEqual(actual[1].slice(-3), ['--', '--title', '中文\n"quote"']);
  const broken = new LinuxDesktop({executeCommand: async () => ({stdout: 'invalid'})});
  await assert.rejects(broken.notify('a', 'b'), /invalid id/);
});
