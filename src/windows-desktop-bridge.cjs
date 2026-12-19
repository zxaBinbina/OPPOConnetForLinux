'use strict';

// Replaces Windows Toast/Mono calls with actual Linux desktop services in the
// parent launcher. Connection, transport and clipboard native APIs are retained.
const {PREFIX} = require('./desktop-protocol.cjs');
const fs = require('node:fs');
const {incrementalReader} = require('./desktop-spool.cjs');

function adaptDesktop(native, options = {}) {
  const inbox = options.inbox || process.env.OPPO_CONNECT_DESKTOP_INBOX;
  const outbox = options.outbox || process.env.OPPO_CONNECT_DESKTOP_OUTBOX;
  const input = options.input || (inbox ? null : process.stdin);
  const output = options.output || (outbox ? {write: text => fs.appendFileSync(outbox, text)} : process.stdout);
  const timeout = options.timeout || 5000;
  let notificationCallback = null;
  let nextId = 1;
  let buffer = '';
  const pending = new Map();
  const send = message => output.write(PREFIX + JSON.stringify(message) + '\n');
  const permission = callback => {
    if (typeof callback !== 'function') throw new TypeError('Notification permission callback is required');
    const id = nextId++;
    const timer = setTimeout(() => {pending.delete(id); callback(false);}, timeout);
    pending.set(id, {callback, timer});
    send({operation: 'notification_permission', id});
  };
  const receive = chunk => {
    buffer += String(chunk);
    if (buffer.length > 1024 * 1024) {buffer = ''; return;}
    for (let index; (index = buffer.indexOf('\n')) >= 0;) {
      const line = buffer.slice(0, index).replace(/\r$/, '');
      buffer = buffer.slice(index + 1);
      if (!line.startsWith(PREFIX)) continue;
      try {
        const message = JSON.parse(line.slice(PREFIX.length));
        if (message.operation === 'notification_permission_result') {
          const request = pending.get(message.id);
          if (request) {clearTimeout(request.timer); pending.delete(message.id); request.callback(message.available === true);}
        } else if (message.operation === 'notification_action' && notificationCallback) {
          notificationCallback(JSON.stringify(message.value));
        }
      } catch (error) {console.error('Linux desktop response:', error.message);}
    }
  };
  let poll;
  if (input) input.on('data', receive);
  else {
    const read = incrementalReader(inbox, receive);
    poll = setInterval(() => {
      try {read();} catch (error) {console.error('Linux desktop inbox:', error.message);}
    }, 100);
    poll.unref();
  }
  const overrides = {
    notificationRegisterCallback(callback) {
      if (typeof callback !== 'function') throw new TypeError('Notification callback is required');
      notificationCallback = callback;
    },
    notificationShowToast(type, payload) {send({operation: 'notification', type, payload, silent: false});},
    notificationSilentShowToast(type, payload) {send({operation: 'notification', type, payload, silent: true});},
    notificationDeleteToast(key) {send({operation: 'notification_delete', key: String(key ?? '')});},
    requestNotificationPermission: permission,
    requestNotificationPermissionRealtime: permission,
    openNotificationPerferences() {send({operation: 'notification_settings'});},
    openNotificationCenter() {send({operation: 'notification_center'});},
  };
  const adapted = {...native, ...overrides};
  Object.defineProperty(adapted, 'disposeLinuxDesktopBridge', {value: () => {
    if (input) input.removeListener('data', receive);
    if (poll) clearInterval(poll);
    for (const request of pending.values()) clearTimeout(request.timer);
    pending.clear();
  }});
  return adapted;
}

module.exports = adaptDesktop;
