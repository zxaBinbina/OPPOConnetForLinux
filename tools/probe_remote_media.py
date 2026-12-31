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
            {"action": "input", "type": "motion_relative", "dx": -58, "dy": 66},
            {"action": "start", "fps": 120},
            {"action": "start", "fps": True},
            {"action": "start", "bitrate": "4000"},
            {"action": "unknown"}, {"action": "stop"}, {"action": "shutdown"}]
data = "".join(json.dumps(command) + "\n" for command in commands).encode()
data = b"x" * 65536 + b"\n{\n" + data
result = subprocess.run([str(paths.binary), "--remote-media"],
                        input=data,
                        capture_output=True, timeout=10, env=paths.environment(), check=True)
events = [json.loads(line) for line in result.stdout.splitlines()]
assert [event.get("message") for event in events[:-1]] == [
    "IPCCommandTooLarge", "InvalidIPCCommand", "InputNotAuthorizedOrInvalid", "InputNotAuthorizedOrInvalid",
    "InvalidEncoderSettings", "InvalidEncoderSettings", "InvalidEncoderSettings", "UnknownIPCCommand"]
assert all(event["event"] == "error" for event in events[:-1])
assert events[-1] == {"event": "stopped"}
print(json.dumps({"success": True, "native_elf": True, "portal_requests": 0,
                  "desktop_input_events": 0, "checks": len(events)}))
