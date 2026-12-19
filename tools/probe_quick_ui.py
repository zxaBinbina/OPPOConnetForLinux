#!/usr/bin/env python3
"""Verify the live Qt Quick interface through its project-private UI socket."""
from pathlib import Path
import json
import socket
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from native_backend import NativePaths

paths = NativePaths.default()
session = json.loads((paths.runtime / "ui-session.json").read_text())
result = {"success": False, "checks": []}


def action(**request):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(3)
        connection.connect(session["socket"])
        connection.sendall((json.dumps(request) + "\n").encode())
        response = json.loads(connection.recv(1024))
        assert response["ok"]
        return response


def screenshot(name):
    target = paths.log.parent / name
    target.unlink(missing_ok=True)
    action(action="screenshot", path=str(target))
    assert target.is_file() and target.stat().st_size > 1000


try:
    ready_deadline = time.monotonic() + 8
    while time.monotonic() < ready_deadline and action(action="state")["file_count"] == 0:
        time.sleep(.1)
    action(action="section", value="devices")
    action(action="click", x=432, y=280)
    assert action(action="state")["section"] == "files", "Device card file button did not respond"
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        data = paths.read_json("ui-state.json", {})
        if data.get("fileCount", 0) > 0 and not data.get("loading"):
            break
        time.sleep(.1)
    assert data.get("fileCount", 0) > 0, "Real phone listing did not reach the UI"
    screenshot("official-files-final.png")
    result["checks"].append("click_file_button_and_read_real_phone_list")
    action(action="section", value="settings")
    time.sleep(.25)
    screenshot("official-settings-final.png")
    result["checks"].append("settings_page")
    action(action="click", x=145, y=700)
    assert action(action="state")["collapsed"], "Sidebar collapse button did not respond"
    time.sleep(.25)
    screenshot("official-sidebar-collapsed.png")
    result["checks"].append("collapsible_sidebar")
    action(action="appearance", collapsed=False)
    action(action="resize", width=880, height=620)
    action(action="section", value="files")
    time.sleep(.25)
    screenshot("official-minimum-window.png")
    result["checks"].append("minimum_window_size")
    action(action="resize", width=1060, height=730)
    action(action="section", value="devices")
    action(action="dialog", value="connect")
    time.sleep(.35)
    screenshot("official-connect-dialog.png")
    result["checks"].append("native_qr_dialog")
    action(action="dialog", value="")
    time.sleep(.25)
    screenshot("official-devices-final.png")
    result["success"] = True
except Exception as error:
    result["error"] = str(error)
finally:
    (paths.log.parent / "quick-ui-probe.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
print(json.dumps(result, ensure_ascii=False))
raise SystemExit(0 if result["success"] else 1)
