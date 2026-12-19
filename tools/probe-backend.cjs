#!/usr/bin/env node
'use strict';

// Desktop-side Windows Node probe. Starts only the two owned test processes,
// checks the original DSP named pipe, and stops those processes before exit.
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const http = require('node:http');
const {spawn} = require('node:child_process');

const [windowsDirectory, logsDirectory] = process.argv.slice(2);
if (!windowsDirectory || !logsDirectory || process.platform !== 'win32') {
  console.error('Run this probe with the bundled Windows Node via scripts/probe-backend.sh.');
  process.exit(2);
}
fs.mkdirSync(logsDirectory, {recursive: true});
const reportPath = path.join(logsDirectory, 'host-backend.json');
const report = {platform: process.platform, node: process.version, processes: [], requests: [], events: [], ok: false};
const ownedProcesses = [];
const save = () => fs.writeFileSync(reportPath, JSON.stringify(report, null, 2) + '\n');
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
function stopOwnedProcesses() {
  for (const child of ownedProcesses) {
    if (child.pid && child.exitCode === null) child.kill();
  }
}
const deadline = setTimeout(() => {
  report.error = {code: 'PROBE_TIMEOUT', message: 'Backend probe exceeded 45 seconds'};
  stopOwnedProcesses();
  save();
  process.exit(1);
}, 45000);

function startProcess(name) {
  const executable = path.join(windowsDirectory, 'daemon', name);
  const output = fs.openSync(path.join(logsDirectory, 'host-' + name + '.log'), 'w');
  const status = {name, exitCode: null, started: false};
  report.processes.push(status);
  const child = spawn(executable, [], {cwd: path.dirname(executable), stdio: ['ignore', output, output], windowsHide: true});
  fs.closeSync(output);
  ownedProcesses.push(child);
  child.on('spawn', () => {status.pid = child.pid; status.started = true; save();});
  child.on('error', error => {status.error = error.message; save();});
  child.on('exit', (code, signal) => {status.exitCode = code; status.signal = signal; save();});
}

function request(requestPath, timeout = 2500) {
  return new Promise((resolve, reject) => {
    const call = http.request({socketPath: String.raw`\\.\pipe\dspipc`, path: requestPath, method: 'GET'}, response => {
      let body = '';
      response.setEncoding('utf8');
      response.on('data', data => {body += data; if (body.length > 1024 * 1024) call.destroy(new Error('Response too large'));});
      response.on('error', reject);
      response.on('end', () => {
        try {resolve({httpStatus: response.statusCode, body: body ? JSON.parse(body) : null});}
        catch (error) {reject(new Error('Invalid DSP JSON: ' + error.message));}
      });
    });
    call.on('error', reject);
    call.setTimeout(timeout, () => call.destroy(new Error('DSP request timeout')));
    call.end();
  });
}

(async () => {
  try {
    startProcess('pantaChannelService.exe');
    startProcess('devicespace.exe');
    save();
    const query = '/get_local_device?scope=2&params=';
    let response = null;
    for (let attempt = 0; attempt < 12; attempt++) {
      await sleep(1000);
      try {response = await request(query); break;}
      catch (error) {report.lastPipeError = {code: error.code || null, message: error.message}; save();}
    }
    if (!response) throw new Error('DSP named pipe did not become available');
    report.requests.push({action: 'get_local_device', response});
    const bridge = require(path.join(windowsDirectory, 'resources', 'neon-bridge', 'index.node'));
    for (const event of ['databus_callback', 'connect_callback']) {
      bridge.subscribe(event, value => {
        if (report.events.length >= 100) return;
        report.events.push({channel: event, value});
        save();
      });
    }
    const parameters = Buffer.from(JSON.stringify({user_path: os.homedir()}), 'utf8').toString('base64');
    const initialized = await request('/init?scope=1&params=' + parameters, 20000);
    report.requests.push({action: 'init', response: initialized});
    report.ok = initialized.httpStatus === 200 && [0, 200].includes(initialized.body?.status);
    if (report.ok) {
      const app = Buffer.from(JSON.stringify({app_name: 'O+Connect'}), 'utf8').toString('base64');
      report.requests.push({action: 'register_app', response: await request('/register_app?scope=1&params=' + app)});
      await sleep(3000);
    }
  } catch (error) {
    report.error = {code: error.code || null, message: error.message};
  } finally {
    clearTimeout(deadline);
    stopOwnedProcesses();
    await sleep(500);
    save();
    console.log(report.ok ? 'DSP initialized; phone pairing is still unverified.' : 'DSP probe failed; see host-backend.json and process logs.');
    process.exit(report.ok ? 0 : 1);
  }
})();
