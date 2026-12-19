'use strict';

const {execFile, spawn} = require('node:child_process');
const {promisify} = require('node:util');
const fs = require('node:fs/promises');
const execute = promisify(execFile);

class LinuxDesktop {
  constructor({executeCommand = execute} = {}) {this.executeCommand = executeCommand;}

  async clipboardText() {
    const result = await this.executeCommand('wl-paste', ['--no-newline', '--type', 'text'], {encoding: 'utf8', timeout: 3000, maxBuffer: 4 * 1024 * 1024});
    return result.stdout;
  }

  async setClipboardText(text) {
    if (typeof text !== 'string') throw new TypeError('Clipboard text must be a string');
    return new Promise((resolve, reject) => {
      const child = spawn('wl-copy', ['--type', 'text/plain;charset=utf-8'], {stdio: ['pipe', 'ignore', 'pipe']});
      let errorOutput = '';
      const timer = setTimeout(() => {child.kill(); reject(new Error('wl-copy timed out'));}, 3000);
      child.stderr.on('data', chunk => {errorOutput += chunk;});
      child.on('error', error => {clearTimeout(timer); reject(error);});
      child.stdin.on('error', error => {clearTimeout(timer); reject(error);});
      child.on('close', code => {clearTimeout(timer); code === 0 ? resolve() : reject(new Error(errorOutput.trim() || 'wl-copy failed: ' + code));});
      child.stdin.end(text);
    });
  }

  async notify(title, body, {icon, replacesId} = {}) {
    const args = ['--app-name=OPPO Connect for Linux', '--print-id'];
    if (icon) args.push('--icon=' + icon);
    if (replacesId !== undefined) {
      if (!Number.isSafeInteger(replacesId) || replacesId < 0) throw new Error('Invalid notification id');
      args.push('--replace-id=' + replacesId);
    }
    args.push('--', String(title), String(body));
    const result = await this.executeCommand('notify-send', args, {encoding: 'utf8', timeout: 3000});
    const id = Number(result.stdout.trim());
    if (!Number.isSafeInteger(id) || id < 0) throw new Error('Notification server returned an invalid id');
    return id;
  }

  async notificationAvailable() {
    try {
      const result = await this.executeCommand('qdbus-qt6', ['org.freedesktop.Notifications',
        '/org/freedesktop/Notifications', 'org.freedesktop.Notifications.GetServerInformation'],
      {encoding: 'utf8', timeout: 3000});
      return Boolean(result.stdout.trim());
    } catch {return false;}
  }

  async closeNotification(id) {
    if (!Number.isSafeInteger(id) || id < 0) throw new Error('Invalid notification id');
    await this.executeCommand('qdbus-qt6', ['org.freedesktop.Notifications',
      '/org/freedesktop/Notifications', 'org.freedesktop.Notifications.CloseNotification', String(id)], {timeout: 3000});
  }

  async notificationSettings() {
    await this.executeCommand('systemsettings', ['kcm_notifications'], {timeout: 10000});
  }

  async openFile(filePath) {
    const target = await fs.realpath(filePath);
    await this.executeCommand('xdg-open', [target], {timeout: 10000});
  }
}

module.exports = {LinuxDesktop};
