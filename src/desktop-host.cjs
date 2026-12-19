'use strict';

const {spawn} = require('node:child_process');
const {notificationModel, nativeNotificationAction} = require('./desktop-protocol.cjs');
const {LinuxDesktop} = require('./linux-desktop.cjs');

class DesktopHost {
  constructor({desktop = new LinuxDesktop(), spawnCommand = spawn, onError = () => {}} = {}) {
    this.desktop = desktop;
    this.spawnCommand = spawnCommand;
    this.onError = onError;
    this.notifications = new Map();
    this.closed = false;
  }

  async handle(message, reply) {
    if (this.closed) return;
    try {
      if (message.operation === 'notification_permission') {
        const available = await this.desktop.notificationAvailable();
        reply({operation: 'notification_permission_result', id: message.id, available});
      } else if (message.operation === 'notification') {
        const model = notificationModel(message.type, message.payload, message.silent);
        if (!model.title && !model.body) return; // The original silent permission warmup.
        this.show(model, reply);
      } else if (message.operation === 'notification_delete') this.remove(message.key);
      else if (message.operation === 'notification_settings' || message.operation === 'notification_center') {
        await this.desktop.notificationSettings();
      }
    } catch (error) {this.onError(error);}
  }

  show(model, reply) {
    const previous = this.notifications.get(model.key);
    const args = ['--app-name=OPPO Connect for Linux', '--print-id', '--wait'];
    if (previous?.id !== null && previous?.id !== undefined) args.push('--replace-id=' + previous.id);
    if (model.silent) args.push('--urgency=low', '--hint=boolean:suppress-sound:true');
    for (const action of model.actions) args.push('--action=' + action.id + '=' + action.label);
    const escapeMarkup = text => String(text).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
    args.push('--', model.title, escapeMarkup(model.body));
    const child = this.spawnCommand('notify-send', args, {stdio: ['ignore', 'pipe', 'pipe']});
    const notification = {child, id: null, model};
    this.notifications.set(model.key, notification);
    if (previous) previous.child.kill();
    let buffer = '';
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', chunk => {
      buffer += chunk;
      for (let index; (index = buffer.indexOf('\n')) >= 0;) {
        const line = buffer.slice(0, index).trim(); buffer = buffer.slice(index + 1);
        if (/^\d+$/.test(line)) notification.id = Number(line);
        else if (this.notifications.get(model.key) === notification) {
          const value = nativeNotificationAction(model, line);
          if (value) reply({operation: 'notification_action', value});
        }
      }
    });
    child.stderr.on('data', chunk => this.onError(new Error(String(chunk).trim())));
    child.on('error', error => this.onError(error));
    child.on('close', () => {
      if (this.notifications.get(model.key) === notification) {
        const value = nativeNotificationAction(model, buffer.trim());
        if (value) reply({operation: 'notification_action', value});
        this.notifications.delete(model.key);
      }
    });
  }

  remove(key) {
    for (const [currentKey, notification] of this.notifications) {
      if (key && currentKey !== key) continue;
      this.notifications.delete(currentKey);
      notification.child.kill();
      if (notification.id !== null) this.desktop.closeNotification(notification.id).catch(this.onError);
    }
  }

  close() {this.remove(''); this.closed = true;}
}

module.exports = {DesktopHost};
