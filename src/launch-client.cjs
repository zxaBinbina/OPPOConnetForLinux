'use strict';

const path = require('node:path');
const fs = require('node:fs');
const {spawn} = require('node:child_process');
const {DesktopHost} = require('./desktop-host.cjs');
const {PREFIX} = require('./desktop-protocol.cjs');
const {incrementalReader} = require('./desktop-spool.cjs');

const root = path.resolve(__dirname, '..');
const runtime = path.join(root, 'work/gui-runtime');
const logPath = path.join(root, 'logs/client-ui.log');
const inbox = path.join(root, 'logs/desktop-inbox.jsonl');
const outbox = path.join(root, 'logs/desktop-outbox.jsonl');
for (const file of [logPath, inbox, outbox]) fs.writeFileSync(file, '');
const writeLog = text => fs.appendFileSync(logPath, text);
const desktop = new DesktopHost({onError: error => writeLog('[Linux desktop] ' + error.message + '\n')});
const windowsPath = value => 'Z:' + value.replaceAll('/', '\\');
const output = fs.openSync(logPath, 'a');
const child = spawn('wine', [path.join(runtime, 'O+Connect.exe'), '--no-sandbox', '--disable-gpu'], {
  cwd: runtime, env: {...process.env, OPPO_CONNECT_LINUX_DESKTOP: '1',
    OPPO_CONNECT_DESKTOP_INBOX: windowsPath(inbox), OPPO_CONNECT_DESKTOP_OUTBOX: windowsPath(outbox)},
  stdio: ['ignore', output, output],
});
fs.closeSync(output);
let buffer = '';
const read = incrementalReader(outbox, chunk => {
  buffer += chunk;
  if (buffer.length > 16 * 1024 * 1024) {writeLog('[Linux desktop] Oversized message discarded\n'); buffer = ''; return;}
  for (let index; (index = buffer.indexOf('\n')) >= 0;) {
    const line = buffer.slice(0, index).replace(/\r$/, ''); buffer = buffer.slice(index + 1);
    if (!line.startsWith(PREFIX)) continue;
    try {
      const message = JSON.parse(line.slice(PREFIX.length));
      desktop.handle(message, reply => fs.appendFileSync(inbox, PREFIX + JSON.stringify(reply) + '\n'));
    } catch (error) {writeLog('[Linux desktop] ' + error.message + '\n');}
  }
});
const poll = setInterval(() => {
  try {read();} catch (error) {writeLog('[Linux desktop] ' + error.message + '\n');}
}, 100);
poll.unref();
child.on('error', error => {writeLog(error.stack + '\n'); desktop.close(); clearInterval(poll); process.exitCode = 1;});
child.on('close', code => {desktop.close(); clearInterval(poll); process.exitCode = code || 0;});
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => {desktop.close(); child.kill();});
