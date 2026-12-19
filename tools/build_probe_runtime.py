#!/usr/bin/env python3
"""Use an unchanged original Electron binary with a separate diagnostic app."""
from pathlib import Path
import hashlib
import json
import shutil

root = Path(__file__).resolve().parents[1]
original = root / 'work/windows'
runtime = root / 'work/probe-runtime'
runtime.mkdir(parents=True, exist_ok=True)
for source in original.iterdir():
    if source.is_file():
        target = runtime / source.name
        if not target.exists() or target.stat().st_size != source.stat().st_size:
            shutil.copy2(source, target)
locales = original / 'locales'
if locales.exists():
    shutil.copytree(locales, runtime / 'locales', dirs_exist_ok=True)

def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()

assert digest(original / 'O+Connect.exe') == digest(runtime / 'O+Connect.exe')
windows_path = lambda value: 'Z:' + str(value).replace('/', '\\')
app = runtime / 'resources/app'
app.mkdir(parents=True, exist_ok=True)
(app / 'package.json').write_text(json.dumps({
    'name': 'oppo-connect-diagnostic', 'version': '0.1.0', 'main': 'main.cjs'
}) + '\n')
main = ''''use strict';
const {app} = require('electron');
app.disableHardwareAcceleration();
const profile = require('node:path').join(process.resourcesPath, '..', 'profile');
require('node:fs').mkdirSync(profile, {recursive: true});
app.setPath('userData', profile);
app.whenReady().then(() => {
  const mode = process.env.OPPO_CONNECT_DIAGNOSTIC_MODE || 'backend';
  if (mode === 'rpc') {
    process.argv = [process.execPath, SCRIPT_WORKER, BRIDGE_PATH, String.raw`\\\\.\\pipe\\dspipc`];
    require(SCRIPT_WORKER);
  } else {
    process.argv = [process.execPath, SCRIPT_PROBE, WINDOWS_DIRECTORY, LOGS_DIRECTORY];
    require(SCRIPT_PROBE);
  }
}).catch(error => {console.error(error); app.exit(1);});
'''
values = {
    'SCRIPT_WORKER': root / 'src/rpc-worker.cjs',
    'BRIDGE_PATH': original / 'resources/neon-bridge/index.node',
    'SCRIPT_PROBE': root / 'tools/probe-backend.cjs',
    'WINDOWS_DIRECTORY': original,
    'LOGS_DIRECTORY': root / 'logs',
}
for key, value in values.items():
    main = main.replace(key, json.dumps(windows_path(value)))
(app / 'main.cjs').write_text(main)
print('Prepared diagnostic runtime; the original executable hash is unchanged.')
