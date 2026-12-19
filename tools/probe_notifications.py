#!/usr/bin/env python3
"""Generate a test notification on the user's known phone and inspect native RX."""
from pathlib import Path
import json
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from native_backend import NativePaths

paths = NativePaths.default()
message = "OPPO Linux notification probe " + uuid.uuid4().hex[:8]
devices = subprocess.run(["kdeconnect-cli", "--list-available", "--id-name-only"],
                         check=True, capture_output=True, text=True, timeout=5).stdout.splitlines()
matching = [line.split(" ", 1) for line in devices if "OnePlus Ace 5" in line]
if len(matching) != 1:
    raise SystemExit("The known OnePlus test phone is not uniquely available to generate a notification")
start = len(paths.log.read_text(errors="replace"))
process = subprocess.run(["kdeconnect-cli", "--device", matching[0][0], "--ping-msg", message],
                         capture_output=True, text=True, timeout=5)
result = {"test_message": message, "request_sent": process.returncode == 0,
          "native_add_received": False, "native_desktop_notification": False}

def decode(value):
    for _ in range(3):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value)
        except ValueError:
            break
    return value

deadline = time.monotonic() + 6
while time.monotonic() < deadline:
    text = paths.log.read_text(errors="replace")[start:]
    for line in text.splitlines():
        if "DataBus RX" not in line or "payload={" not in line:
            continue
        try:
            outer = json.loads(line.split("payload=", 1)[1])
        except ValueError:
            continue
        payload = decode(outer.get("dbs_msg_payload"))
        if not isinstance(payload, dict) or payload.get("key") != "HeySynergy_Notification_Add":
            continue
        notification = decode(payload.get("value"))
        if message not in json.dumps(notification, ensure_ascii=False):
            continue
        result["native_add_received"] = True
        result["notification_keys"] = list(notification) if isinstance(notification, dict) else []
        packet = paths.log.parent / "notification-test-packet.json"
        packet.write_text(json.dumps(outer, ensure_ascii=False, indent=2))
        packet.chmod(0o600)
    notices = paths.read_json("oplus-connectd-notifs.json", [])
    result["native_desktop_notification"] = any(message in json.dumps(item, ensure_ascii=False) for item in notices)
    if result["native_desktop_notification"]:
        break
    time.sleep(.1)
target = paths.log.parent / "native-notification-probe.json"
target.write_text(json.dumps(result, ensure_ascii=False, indent=2))
target.chmod(0o600)
print(json.dumps(result, ensure_ascii=False))
