'use strict';

// Runs in Windows Node for the original bridge, or Linux Node for transport tests.
const readline = require('node:readline');
const http = require('node:http');
const [bridgePath, socketPath] = process.argv.slice(2);
const PREFIX = 'OPPO_RPC ';
const send = message => process.stdout.write(PREFIX + JSON.stringify(message) + '\n');

function encode(value) {
  if (value === undefined) return {$type: 'undefined'};
  if (typeof value === 'bigint') return {$type: 'bigint', value: String(value)};
  if (Buffer.isBuffer(value)) return {$type: 'buffer', value: value.toString('base64')};
  if (Array.isArray(value)) return value.map(encode);
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, encode(item)]));
  return value;
}

function decode(value, requestId) {
  if (value?.$type === 'callback') return (...args) => send({type: 'callback', id: requestId, callback: value.id, args: encode(args)});
  if (value?.$type === 'buffer') return Buffer.from(value.value, 'base64');
  if (value?.$type === 'bigint') return BigInt(value.value);
  if (value?.$type === 'undefined') return undefined;
  if (Array.isArray(value)) return value.map(item => decode(item, requestId));
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, decode(item, requestId)]));
  return value;
}

function pipeRequest({method = 'GET', path, body, timeout = 10000}) {
  if (!socketPath) throw new Error('DSP socket path is not configured');
  const data = body == null ? null : JSON.stringify(body);
  return new Promise((resolve, reject) => {
    const request = http.request({socketPath, method, path,
      headers: data ? {'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data)} : {}}, response => {
      const chunks = [];
      let size = 0;
      response.on('data', chunk => {
        size += chunk.length;
        if (size > 8 * 1024 * 1024) request.destroy(new Error('DSP response exceeds 8 MiB'));
        else chunks.push(chunk);
      });
      response.on('error', reject);
      response.on('end', () => {
        const text = Buffer.concat(chunks).toString('utf8');
        try {resolve({statusCode: response.statusCode, body: text ? JSON.parse(text) : null});}
        catch {reject(new Error('DSP returned invalid JSON'));}
      });
    });
    request.on('error', reject);
    request.setTimeout(timeout, () => request.destroy(new Error('DSP request timed out')));
    if (data) request.write(data);
    request.end();
  });
}

let bridge;
try {
  bridge = require(bridgePath);
  send({type: 'ready', exports: Object.getOwnPropertyNames(bridge)});
} catch (error) {
  send({type: 'fatal', error: {code: error.code, message: error.message}});
  process.exit(1);
}
const input = readline.createInterface({input: process.stdin, crlfDelay: Infinity});
input.on('line', async line => {
  let request;
  try {
    request = JSON.parse(line);
    if (!Number.isSafeInteger(request.id) || request.id < 1) throw new Error('Invalid request id');
    let result;
    if (request.method === '$http') result = await pipeRequest(request.args[0]);
    else {
      if (!Object.hasOwn(bridge, request.method) || typeof bridge[request.method] !== 'function') {
        throw new Error('Native API is unavailable: ' + request.method);
      }
      result = await bridge[request.method](...decode(request.args, request.id));
    }
    send({type: 'result', id: request.id, value: encode(result)});
  } catch (error) {
    send({type: 'error', id: request?.id, error: {code: error.code, message: error.message}});
  }
});
input.on('close', () => process.exit(0));
