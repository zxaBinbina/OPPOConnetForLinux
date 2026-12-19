#!/usr/bin/env python3
"""Capture a selected X11 application window for local UI verification."""
import sys
from PySide6.QtGui import QGuiApplication

if len(sys.argv) != 3:
    raise SystemExit('Usage: capture_window.py WINDOW_ID OUTPUT_PNG')
window = int(sys.argv[1], 0)
destination = sys.argv[2]
app = QGuiApplication(['oppo-ui-check'])
capture = app.primaryScreen().grabWindow(window)
if capture.isNull() or not capture.save(destination):
    raise SystemExit('Could not capture selected application window')
print(f'{capture.width()}x{capture.height()}: {destination}')
