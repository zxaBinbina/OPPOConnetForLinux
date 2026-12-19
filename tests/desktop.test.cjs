'use strict';

const {test} = require('node:test');
const assert = require('node:assert/strict');
const {EventEmitter} = require('node:events');
const {PassThrough} = require('node:stream');
const adaptDesktop = require('../src/windows-desktop-bridge.cjs');
const {DesktopHost} = require('../src/desktop-host.cjs');
const {notificationModel, nativeNotificationAction, PREFIX} = require('../src/desktop-protocol.cjs');
const {LinuxDesktop} = require('../src/linux-desktop.cjs');
const {incrementalReader} = require('../src/desktop-spool.cjs');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

function bridgeFixture(timeout = 500) {
  const input = new EventEmitter();
  const frames = [];
  const output = {write(line) {frames.push(JSON.parse(line.slice(PREFIX.length)));}};
  const native = {subscribe() {return 'original subscription';},
    notificationRegisterCallback() {throw new Error('Windows Toast must not be invoked');},
    requestNotificationPermission() {throw new Error('Windows permission must not be invoked');}};
  return {input, frames, bridge: adaptDesktop(native, {input, output, timeout})};
}

test('desktop bridge retains the connection API and routes notifications without invoking Windows Toast', () => {
  const {bridge, frames} = bridgeFixture();
  assert.equal(bridge.subscribe(), 'original subscription');
  bridge.notificationRegisterCallback(() => {});
  bridge.notificationShowToast(2, '{"verification_code":"123456"}');
  assert.deepEqual(frames[0], {operation: 'notification', type: 2, payload: '{"verification_code":"123456"}', silent: false});
  bridge.disposeLinuxDesktopBridge();
});

test('notification permission uses the actual host reply, including fragmented protocol frames', async () => {
  const {bridge, frames, input} = bridgeFixture();
  const result = new Promise(resolve => bridge.requestNotificationPermission(resolve));
  const reply = PREFIX + JSON.stringify({operation: 'notification_permission_result', id: frames[0].id, available: false}) + '\n';
  input.emit('data', reply.slice(0, 13)); input.emit('data', reply.slice(13));
  assert.equal(await result, false);
  bridge.disposeLinuxDesktopBridge();
});

test('missing host permission response times out as unavailable', async () => {
  const {bridge} = bridgeFixture(10);
  assert.equal(await new Promise(resolve => bridge.requestNotificationPermissionRealtime(resolve)), false);
  bridge.disposeLinuxDesktopBridge();
});

test('Linux actions preserve the original verification-code callback schema', () => {
  const model = notificationModel(2, {verification_code: '123456', copyVerificationCode: '复制', sms_content: '短信内容'});
  assert.equal(model.body, '短信内容');
  assert.deepEqual(nativeNotificationAction(model, 'copy'), {NotificationType: 2, ActionType: 'CopyVerificationCode', key: '123456'});
  const {bridge, input} = bridgeFixture();
  let received;
  bridge.notificationRegisterCallback(value => {received = JSON.parse(value);});
  input.emit('data', PREFIX + JSON.stringify({operation: 'notification_action', value: nativeNotificationAction(model, 'copy')}) + '\n');
  assert.equal(received.ActionType, 'CopyVerificationCode');
  bridge.disposeLinuxDesktopBridge();
});

test('notification service failures are represented as unavailable', async () => {
  const desktop = new LinuxDesktop({executeCommand: async () => {throw new Error('No session bus');}});
  assert.equal(await desktop.notificationAvailable(), false);
  const host = new DesktopHost({desktop});
  let reply;
  await host.handle({operation: 'notification_permission', id: 7}, value => {reply = value;});
  assert.deepEqual(reply, {operation: 'notification_permission_result', id: 7, available: false});
  host.close();
});

test('replaced notifications ignore old action events and accept a final action without a newline', () => {
  const children = [];
  const desktop = {async closeNotification() {}};
  const spawnCommand = (command, args) => {
    const child = new EventEmitter(); child.stdout = new PassThrough(); child.stderr = new PassThrough();
    child.args = args; child.killed = false; child.kill = () => {child.killed = true; child.emit('close', 0);};
    children.push(child); return child;
  };
  const host = new DesktopHost({desktop, spawnCommand});
  const replies = [];
  const model = notificationModel(2, {verification_code: '123456', sms_content: '<bold>&text'});
  host.show(model, value => replies.push(value));
  children[0].stdout.write('42\n');
  host.show(model, value => replies.push(value));
  assert(children[1].args.includes('--replace-id=42'));
  assert.equal(children[1].args.at(-1), '&lt;bold&gt;&amp;text');
  children[0].stdout.write('copy\n');
  assert.equal(replies.length, 0);
  children[1].stdout.write('43\ncopy'); children[1].emit('close', 0);
  assert.equal(replies.length, 1);
  assert.equal(replies[0].value.ActionType, 'CopyVerificationCode');
  host.close();
});

test('file transport preserves split UTF-8 characters and resumes after truncation', t => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'oppo-desktop-spool-'));
  t.after(() => fs.rmSync(directory, {recursive: true, force: true}));
  const file = path.join(directory, 'messages');
  const received = [];
  const read = incrementalReader(file, value => received.push(value));
  const data = Buffer.from('验证码\n', 'utf8');
  fs.writeFileSync(file, data.subarray(0, 2)); read();
  fs.appendFileSync(file, data.subarray(2)); read();
  assert.equal(received.join(''), '验证码\n');
  fs.writeFileSync(file, 'next\n'); read();
  assert.equal(received.at(-1), 'next\n');
});
