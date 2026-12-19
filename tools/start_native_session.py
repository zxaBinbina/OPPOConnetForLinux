#!/usr/bin/env python3
"""Run the development client in the user manager, outside the agent's PTY."""
from pathlib import Path
import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from native_backend import NativePaths, PROJECT_ROOT

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--stop", action="store_true")
args = parser.parse_args()
paths = NativePaths.default()
paths.prepare()
suffix = hashlib.sha256(os.fsencode(PROJECT_ROOT)).hexdigest()[:10]
unit = f"oppo-connect-linux-{suffix}.service"
if args.stop:
    subprocess.run(["systemctl", "--user", "stop", unit], check=True)
    print(f"Stopped {unit}")
    raise SystemExit(0)
if paths.client_alive():
    session = paths.read_json("ui-session.json", {})
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(1)
        connection.connect(session["socket"])
        connection.sendall(b'{"action":"show"}\n')
    print(json.dumps({"already_running": True, "unit": unit}))
    raise SystemExit(0)
if paths.backend_available():
    raise SystemExit("A project backend is running without a frontend; inspect it before starting another instance.")
log = PROJECT_ROOT / "logs/quick-service.log"
command = ["systemd-run", "--user", "--collect", f"--unit={unit}",
           "--description=OPPO Connect Linux development client",
           "--property=Type=exec", f"--property=WorkingDirectory={PROJECT_ROOT}",
           f"--property=StandardOutput=append:{log}", f"--property=StandardError=append:{log}"]
for key in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
            "XAUTHORITY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP"):
    if key in os.environ:
        command.append(f"--setenv={key}={os.environ[key]}")
command += ["--", str(PROJECT_ROOT / "scripts/run-native.sh")]
subprocess.run(command, check=True)
print(json.dumps({"unit": unit, "started": True}))
