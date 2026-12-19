'use strict';

const {spawn} = require('node:child_process');
const path = require('node:path');
const PREFIX = 'OPPO_RPC ';

function decode(value) {
  if (value?.$type === 'undefined') return undefined;
  if (value?.$type === 'buffer') return Buffer.from(value.value, 'base64');
  if (value?.$type === 'bigint') return BigInt(value.value);
  if (Array.isArray(value)) return value.map(decode);
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, decode(item)]));
  return value;
}

class BridgeClient {
  constructor({command, args, env = process.env, timeout = 15000, onLog = () => {}}) {
    this.timeout = timeout;
    this.onLog = onLog;
    this.nextId = 1;
    this.pending = new Map();
    this.callbacks = new Map();
    this.buffer = '';
    this.closed = false;
    this.ready = new Promise((resolve, reject) => {this.resolveReady = resolve; this.rejectReady = reject;});
    this.ready.catch(() => {});
    this.child = spawn(command, args, {env, stdio: ['pipe', 'pipe', 'pipe']});
    this.child.stdout.setEncoding('utf8');
    this.child.stdout.on('data', chunk => this.receive(chunk));
    this.child.stderr.on('data', chunk => onLog(String(chunk)));
    this.child.stdout.on('error', error => {this.fail(error); this.child.kill();});
    this.child.stderr.on('error', error => {this.fail(error); this.child.kill();});
    this.child.on('error', error => this.fail(error));
    // close follows stdout/stderr draining; exit can precede the final response.
    this.child.on('close', (code, signal) => this.fail(new Error(`Bridge worker exited: ${code ?? signal}`)));
    this.child.stdin.on('error', error => this.fail(error));
    this.startupTimer = setTimeout(() => {this.fail(new Error('Bridge worker startup timed out')); this.child.kill();}, timeout);
  }

  receive(chunk) {
    this.buffer += chunk;
    if (this.buffer.length > 16 * 1024 * 1024) {
      this.fail(new Error('Bridge worker line exceeds 16 MiB'));
      this.child.kill();
      return;
    }
    for (let index; (index = this.buffer.indexOf('\n')) >= 0;) {
      const line = this.buffer.slice(0, index).replace(/\r$/, '');
      this.buffer = this.buffer.slice(index + 1);
      if (!line.startsWith(PREFIX)) {this.onLog(line); continue;}
      try {this.dispatch(JSON.parse(line.slice(PREFIX.length)));}
      catch (error) {this.fail(new Error('Invalid bridge response: ' + error.message)); this.child.kill();}
    }
  }

  dispatch(message) {
    if (message.type === 'ready') {
      clearTimeout(this.startupTimer);
      this.exports = message.exports;
      this.resolveReady(message.exports);
    } else if (message.type === 'fatal') this.fail(Object.assign(new Error(message.error.message), {code: message.error.code}));
    else if (message.type === 'callback') {
      const callback = this.callbacks.get(message.id)?.get(message.callback);
      if (callback) {
        try {callback(...decode(message.args));}
        catch (error) {this.onLog('Bridge callback failed: ' + error.message);}
      }
    } else {
      const pending = this.pending.get(message.id);
      if (!pending) return;
      clearTimeout(pending.timer);
      this.pending.delete(message.id);
      if (message.type === 'error') {
        this.callbacks.delete(message.id);
        pending.reject(Object.assign(new Error(message.error.message), {code: message.error.code}));
      } else if (message.type === 'result') pending.resolve(decode(message.value));
      else throw new Error('Unknown bridge message type');
    }
  }

  request(method, args = []) {
    const id = this.nextId++;
    const callbackMap = new Map();
    const encode = value => {
      if (typeof value === 'function') {const callbackId = callbackMap.size; callbackMap.set(callbackId, value); return {$type: 'callback', id: callbackId};}
      if (value === undefined) return {$type: 'undefined'};
      if (Buffer.isBuffer(value)) return {$type: 'buffer', value: value.toString('base64')};
      if (typeof value === 'bigint') return {$type: 'bigint', value: String(value)};
      if (Array.isArray(value)) return value.map(encode);
      if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, encode(item)]));
      return value;
    };
    const encodedArgs = encode(args);
    const result = this.ready.then(() => {
      if (this.closed) throw new Error('Bridge client is closed');
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          this.pending.delete(id);
          this.callbacks.delete(id);
          reject(new Error('Bridge request timed out: ' + method));
        }, this.timeout);
        this.pending.set(id, {resolve, reject, timer});
        if (callbackMap.size) this.callbacks.set(id, callbackMap);
        this.child.stdin.write(JSON.stringify({id, method, args: encodedArgs}) + '\n', error => {
          if (error) this.fail(error);
        });
      });
    });
    return {id, result, release: () => this.callbacks.delete(id)};
  }

  http(options) {return this.request('$http', [options]).result;}

  fail(error) {
    this.closed = true;
    clearTimeout(this.startupTimer);
    this.rejectReady(error);
    for (const pending of this.pending.values()) {clearTimeout(pending.timer); pending.reject(error);}
    this.pending.clear();
    this.callbacks.clear();
  }

  close() {
    if (this.closed) return;
    this.fail(new Error('Bridge client closed'));
    this.child.stdin.end();
    this.stopTimer = setTimeout(() => this.child.kill(), 1000);
    this.stopTimer.unref();
    this.child.once('exit', () => clearTimeout(this.stopTimer));
  }

  static forWine(projectRoot) {
    return new BridgeClient({command: 'wine', args: [
      path.join(projectRoot, 'work', 'probe-runtime', 'O+Connect.exe'), '--no-sandbox',
    ], env: {...process.env, OPPO_CONNECT_DIAGNOSTIC_MODE: 'rpc',
      WINEPREFIX: path.join(projectRoot, 'work', 'wineprefix'), WINEDEBUG: '-all',
      XDG_CACHE_HOME: path.join(projectRoot, 'work', 'xdg', 'cache'),
      XDG_CONFIG_HOME: path.join(projectRoot, 'work', 'xdg', 'config'),
      XDG_DATA_HOME: path.join(projectRoot, 'work', 'xdg', 'data')}});
  }
}

module.exports = {BridgeClient};
