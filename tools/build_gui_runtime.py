#!/usr/bin/env python3
"""Build a local compatibility copy; never modify the supplied installer or EXE."""
from pathlib import Path
import copy
import hashlib
import json
import shutil
import struct

root = Path(__file__).resolve().parents[1]
original = root / 'work/windows'
runtime = root / 'work/gui-runtime'
runtime.mkdir(parents=True, exist_ok=True)
for source in original.iterdir():
    if source.is_file():
        target = runtime / source.name
        if not target.exists() or target.stat().st_size != source.stat().st_size:
            shutil.copy2(source, target)
if (original / 'locales').exists():
    shutil.copytree(original / 'locales', runtime / 'locales', dirs_exist_ok=True)
for directory in ['app_process', 'daemon', 'bin', 'childprocess']:
    if (original / directory).exists():
        shutil.copytree(original / directory, runtime / directory, dirs_exist_ok=True)
resources = runtime / 'resources'
resources.mkdir(exist_ok=True)
desktop_modules = ['windows-desktop-bridge.cjs', 'desktop-protocol.cjs', 'desktop-spool.cjs']
for module in desktop_modules:
    shutil.copy2(root / 'src' / module, resources / module)
for source in (original / 'resources').iterdir():
    if source.name == 'app.asar':
        continue
    if source.is_dir():
        shutil.copytree(source, resources / source.name, dirs_exist_ok=True)
    else:
        shutil.copy2(source, resources / source.name)

def entries(header, prefix=''):
    for name, item in header.get('files', {}).items():
        full = prefix + name
        if 'files' in item:
            yield from entries(item, full + '/')
        else:
            yield full, item

archive = original / 'resources/app.asar'
with archive.open('rb') as source:
    sizes = struct.unpack('<4I', source.read(16))
    header = json.loads(source.read(sizes[3]))
    source_start = 8 + sizes[1]
    patched = copy.deepcopy(header)
    chunks = []
    offset = 0
    patch_count = 0
    original_items = dict(entries(header))
    for name, item in entries(patched):
        if item.get('unpacked') or 'link' in item:
            raise SystemExit('This package requires unsupported unpacked/link handling: ' + name)
        old = original_items[name]
        source.seek(source_start + int(old['offset']))
        data = source.read(old['size'])
        if name == 'background.js':
            patches = [
                (b't&&200===t.status&&i.a.emit(r.ConnectionEventType.RESTART_DISCOVERY_AFTER_INIT_SUCCESS)',
                 b't&&(0===t.status||200===t.status)&&i.a.emit(r.ConnectionEventType.RESTART_DISCOVERY_AFTER_INIT_SUCCESS)'),
                (b'n.d(t,"logger",(function(){return a.a}))',
                 b'n.d(t,"logger",(function(){return a.a||{debug:console.debug.bind(console),info:console.info.bind(console),warn:console.warn.bind(console),error:console.error.bind(console)}}))'),
                (b'const o=i(r);t.default=o;const _={DATABUS_CALLBACK:',
                 b'const o=i(r);t.default=process.env.OPPO_CONNECT_LINUX_DESKTOP==="1"?i(a.join(process.resourcesPath,"windows-desktop-bridge.cjs"))(o):o;const _={DATABUS_CALLBACK:'),
            ]
            for before, after in patches:
                if data.count(before) != 1:
                    raise SystemExit('Compatibility patch does not match this application version')
                data = data.replace(before, after)
                patch_count += 1
        item['offset'] = str(offset)
        item['size'] = len(data)
        integrity = item.get('integrity')
        if integrity:
            if integrity.get('algorithm') != 'SHA256':
                raise SystemExit('Unsupported ASAR integrity algorithm')
            integrity['hash'] = hashlib.sha256(data).hexdigest()
            block_size = integrity['blockSize']
            integrity['blocks'] = [hashlib.sha256(data[start:start + block_size]).hexdigest()
                                   for start in range(0, len(data), block_size)]
        chunks.append(data)
        offset += len(data)
assert patch_count == 3
raw_header = json.dumps(patched, ensure_ascii=False, separators=(',', ':')).encode('utf8')
padding = (-len(raw_header)) % 4
header_size = len(raw_header) + padding + 8
with (resources / 'app.asar').open('wb') as output:
    output.write(struct.pack('<4I', 4, header_size, header_size - 4, len(raw_header)))
    output.write(raw_header)
    output.write(b'\0' * padding)
    for data in chunks:
        output.write(data)

def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()

assert digest(original / 'O+Connect.exe') == digest(runtime / 'O+Connect.exe')
(runtime / 'compatibility.json').write_text(json.dumps({
    'version': '17.100.15', 'executable_unchanged': True,
    'patches': ['Accept DSP initialization status 0 as success',
                'Use console logging until the asynchronous file logger is initialized'],
    'desktop_adapter': 'Linux notifications through notify-send replace Windows Toast/Mono calls',
    'scope': 'Experimental Wine compatibility build; phone pairing is not yet verified'
}, ensure_ascii=False, indent=2) + '\n')
print(runtime)
