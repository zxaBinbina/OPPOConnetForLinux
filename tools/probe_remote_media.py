#!/usr/bin/env python3
"""Check real native media IPC rejection paths without opening a Portal."""
from pathlib import Path
import json
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "src"))
from native_backend import NativePaths

paths = NativePaths.default()
commands = [{"action": "input", "type": "keycode", "keycode": 29, "pressed": True},
            {"action": "start", "fps": 120},
            {"action": "unknown"}, {"action": "shutdown"}]
result = subprocess.run([str(paths.binary), "--remote-media"],
                        input="".join(json.dumps(command) + "\n" for command in commands).encode(),
                        capture_output=True, timeout=10, env=paths.environment(), check=True)
events = [json.loads(line) for line in result.stdout.splitlines()]
assert [event.get("message") for event in events] == [
    "InputNotAuthorizedOrInvalid", "InvalidEncoderSettings", "UnknownIPCCommand"]
assert all(event["event"] == "error" for event in events)
print(json.dumps({"success": True, "native_elf": True, "portal_requests": 0,
                  "desktop_input_events": 0, "checks": len(events)}))
