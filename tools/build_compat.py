#!/usr/bin/env python3
"""Build a forwarding API-set DLL for Wine's existing dbghelp implementation."""
from pathlib import Path
import shutil
import subprocess

root = Path(__file__).resolve().parents[1]
compiler = shutil.which('x86_64-w64-mingw32-gcc')
if not compiler:
    raise SystemExit('MinGW x86_64 GCC is required to build the compatibility DLL')
target = root / 'work/windows/daemon/api-ms-win-core-debug-minidump-l1-1-0.dll'
target.parent.mkdir(parents=True, exist_ok=True)
subprocess.run([compiler, '-shared', '-nostdlib', '-Wl,--entry,0',
                '-Wl,--no-insert-timestamp', str(root / 'compat/minidump.def'),
                '-o', str(target)], check=True)
print(target)
iconv = Path('/usr/x86_64-w64-mingw32/sys-root/mingw/bin/iconv.dll')
if iconv.exists():
    # Wine Mono needs this Windows DLL; Fedora ships it with mingw64-win-iconv.
    destinations = [root / 'work/windows/iconv.dll',
                    root / 'work/wineprefix/drive_c/windows/system32/iconv.dll']
    for destination in destinations:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(iconv, destination)
    print('Installed the system-provided Windows iconv DLL in the project runtime/prefix.')
else:
    print('Windows iconv.dll was not found; Wine Mono may require mingw64-win-iconv.')
