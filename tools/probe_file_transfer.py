#!/usr/bin/env python3
"""Round-trip a newly created test file through the user's paired native phone."""
from pathlib import Path
import hashlib
import json
import os
import socket
import sys
import time
import uuid
import argparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from native_backend import NativePaths, PHONE_INBOX, file_command, file_list_request, normalize_file_response, send_control

paths = NativePaths.default()
result = {"success": False, "native": True}
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--resume", action="store_true", help="校验上次测试的同一个文件，不再发送新文件")
arguments = parser.parse_args()


def request_files(directory):
    state = paths.read_json("oplus-connectd-state.json", {})
    request = file_list_request(state.get("device_id", ""), directory)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(6)
        connection.connect(str(paths.runtime / "oplus-connectd-oshare.sock"))
        connection.sendall((json.dumps(request, ensure_ascii=False) + "\n").encode())
        buffer = b""
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            block = connection.recv(65536)
            if not block:
                raise EOFError("OShare channel closed")
            buffer += block
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                try:
                    response = json.loads(line)
                except ValueError:
                    continue
                if isinstance(response, dict) and response.get("sessionId") == request["sessionId"]:
                    return normalize_file_response(response, directory)
        raise TimeoutError("Phone file list timed out")


try:
    if not paths.read_json("oplus-connectd-state.json", {}).get("connected"):
        raise RuntimeError("Native phone is not connected")
    capability = paths.read_json("oplus-connectd-capabilities.json", {})
    if not capability.get("file_ready"):
        raise RuntimeError("Native phone file service is not ready")
    if arguments.resume:
        name = json.loads((paths.log.parent / "native-file-transfer.json").read_text())["file"]
    else:
        name = f"OPPO_Linux_测试_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}.txt"
    source = paths.log.parent / name
    if arguments.resume:
        data = source.read_bytes()
    else:
        data = ("OPPO Connect for Linux\n原生文件传输验证\n" + uuid.uuid4().hex + "\n").encode()
        source.write_bytes(data)
        source.chmod(0o600)
    result.update({"file": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    if not arguments.resume:
        send_control(paths, file_command("put", [str(source)]))
    directories = list(dict.fromkeys([PHONE_INBOX, capability.get("default_path", PHONE_INBOX)]))
    remote_path = None
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline and not remote_path:
        time.sleep(.6)
        for directory in directories:
            try:
                items = request_files(directory)
            except (ValueError, OSError, TimeoutError):
                continue
            remote_path = next((item["path"] for item in items if item["name"] == name), None)
            if remote_path:
                break
    if not remote_path:
        raise TimeoutError("Uploaded test file not found in the phone inbox")
    result["upload_verified"] = True
    result["phone_path"] = remote_path
    destination = paths.downloads / name
    if not destination.exists():
        send_control(paths, file_command("get", [remote_path]))
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if destination.is_file() and destination.read_bytes() == data:
            result["download_verified"] = True
            result["success"] = True
            break
        time.sleep(.2)
    if not result["success"]:
        raise TimeoutError("Downloaded test file did not match original bytes")
except Exception as error:
    result["error"] = str(error)
finally:
    target = paths.log.parent / "native-file-transfer.json"
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    target.chmod(0o600)
print(json.dumps(result, ensure_ascii=False))
raise SystemExit(0 if result["success"] else 1)
