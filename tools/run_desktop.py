#!/usr/bin/env python3
"""Run a task command with this user's live KDE desktop environment."""
from pathlib import Path
import os
import sys

keys = {'DISPLAY', 'WAYLAND_DISPLAY', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS',
        'XAUTHORITY', 'XDG_SESSION_TYPE', 'XDG_CURRENT_DESKTOP'}
desktop = {}
for process in Path('/proc').iterdir():
    if not process.name.isdigit():
        continue
    try:
        if process.stat().st_uid != os.getuid():
            continue
        if (process / 'comm').read_text().strip() not in {'plasmashell', 'kwin_wayland'}:
            continue
        values = dict(value.split('=', 1) for value in
                      (process / 'environ').read_bytes().decode().split('\0') if '=' in value)
        desktop.update({key: value for key, value in values.items() if key in keys})
    except (OSError, UnicodeError):
        continue
if not desktop.get('DISPLAY') and not desktop.get('WAYLAND_DISPLAY'):
    raise SystemExit('No active desktop session found')
if len(sys.argv) < 2:
    raise SystemExit('Usage: run_desktop.py COMMAND [ARGUMENT ...]')
os.environ.update(desktop)
os.execvp(sys.argv[1], sys.argv[1:])
