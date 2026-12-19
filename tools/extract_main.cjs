#!/usr/bin/env node
'use strict';

// Capture Webpack's module table without invoking the application entrypoint.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.resolve(__dirname, '..');
const source = fs.readFileSync(path.join(root, 'work/asar/background.js'), 'utf8');
const entry = 'n(n.s=952)';
if (source.split(entry).length !== 2) throw new Error('Unexpected Webpack entry; inspect this package before extracting');
const scope = {};
vm.runInNewContext(source.replace(entry, 'globalThis.__bundle={modules:e}'), scope, {timeout: 5000});
const output = path.join(root, 'work/main-modules');
fs.mkdirSync(output, {recursive: true});
const index = [];
for (let id = 0; id < scope.__bundle.modules.length; id++) {
  const module = scope.__bundle.modules[id];
  if (typeof module !== 'function') continue;
  const text = module.toString();
  const tags = ['getDspUrl', 'register_app', 'subscribe', 'clipboard_data', 'notification_sync',
    'oshare', 'O+Connect Service', 'getQrCodeUrl', 'note_get_token'].filter(tag => text.includes(tag));
  if (!tags.length) continue;
  fs.writeFileSync(path.join(output, id + '.js'), text + '\n');
  index.push({id, bytes: text.length, tags});
}
fs.writeFileSync(path.join(root, 'reports/main-modules-index.json'), JSON.stringify(index, null, 2) + '\n');
console.log(`Recovered ${index.length} relevant modules; the application entrypoint was not executed.`);
