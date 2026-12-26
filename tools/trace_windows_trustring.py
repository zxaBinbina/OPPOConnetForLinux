#!/usr/bin/env python3
"""Observe only NDSF request shapes in the pinned official Windows service."""
from collections import Counter
from pathlib import Path
import argparse
import hashlib
import json
import os
import sys
import threading
import time

from trace_windows_seamless import PROCESS_NAME, PROFILE_SHA256, profile_matches

EVENTS = {"hook_installed", "hook_install_failed", "request_shape", "signing_shape",
          "signing_result", "response_shape", "verification_shape", "context_shape", "read_failed"}
HOOKS = {"public_key_request", "key_list_request", "signing_input", "signing_output",
         "common_response", "registration_verification", "context_domain", "context_brand"}
FIELDS = {"auth", "deviceId", "deviceType", "pk", "timestamp", "sign", "keyId", "ownerId", "version", "list"}


def safe_event(event):
    """Allow only known labels, counts and booleans; reject raw values."""
    if not isinstance(event, dict) or event.get("event") not in EVENTS or event.get("hook") not in HOOKS:
        return None
    result = {"event": event["event"], "hook": event["hook"]}
    domains = {"pcassistant-account-gl.oppo.com", "pcassistant-account-cn.oppo.com",
               "pcassistant-opacc-gl.oppo.com", "crypto-dsf-cn.allawntech.com", "crypto-dsf-cn.allawnos.com"}
    for key in ("endpoint_host", "domain"):
        if event.get(key) in domains:
            result[key] = event[key]
    if event.get("endpoint_path") in {"/publicKey/accessToken", "/keyList/accessToken"}:
        result["endpoint_path"] = event["endpoint_path"]
    if event.get("brand") in {"Heytap", "OPPO", "OnePlus", "Realme"}:
        result["brand"] = event["brand"]
    for key in ("sequence", "poll_state", "private_bytes", "input_bytes", "unknown_fields", "signature_bytes", "error_code"):
        value = event.get(key)
        if type(value) is int and -(2**31) <= value <= 2**31 - 1:
            result[key] = value
    for key in ("success", "has_success", "der_sequence", "has_version", "has_sign",
                "signing_matches_body", "signature_matches_signer"):
        if type(event.get(key)) is bool:
            result[key] = event[key]
    if event.get("data_kind") in {"string", "object", "null", "undefined", "number", "boolean"}:
        result["data_kind"] = event["data_kind"]
    fields = event.get("fields", [])
    if not isinstance(fields, list) or len(fields) > 16:
        return None
    if fields:
        result["fields"] = []
        for field in fields:
            if not isinstance(field, dict) or field.get("name") not in FIELDS:
                return None
            count = field.get("bytes")
            if type(count) is not int or not 0 <= count <= 65536:
                return None
            shape = {"name": field["name"], "bytes": count}
            for key in ("decimal", "base64", "hex", "lowercase", "json_object", "der_sequence", "uncompressed_point"):
                if type(field.get(key)) is bool:
                    shape[key] = field[key]
            if field.get("prefix") in {"0_", "1_", "none"}:
                shape["prefix"] = field["prefix"]
            if field.get("enum") in {"0", "1", "2", "3", "unknown"}:
                shape["enum"] = field["enum"]
            decoded = field.get("decoded_bytes")
            if type(decoded) is int and 0 <= decoded <= 4096:
                shape["decoded_bytes"] = decoded
            result["fields"].append(shape)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration", type=int, default=180)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    if not 15 <= args.duration <= 300:
        raise SystemExit("duration must be between 15 and 300 seconds")
    source = Path(__file__).with_name("windows_trustring_agent.js").read_text(encoding="utf-8")
    if args.check:
        print(json.dumps({"source": bool(source), "sha256": PROFILE_SHA256, "passive": True, "raw_values_saved": False}))
        return
    if sys.platform != "win32":
        raise SystemExit("请在 Windows 虚拟机内运行。保持现有 NAT 网络，不需要接网线。")
    try:
        import frida
    except ImportError:
        raise SystemExit('请先运行：py -3 -m pip install "frida>=17,<18"')
    output = args.output or Path.cwd() / time.strftime("trustring-trace-%Y%m%d-%H%M%S")
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    stream = os.fdopen(os.open(output / "trustring-events.jsonl", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8")
    lock = threading.Lock()
    counts, errors, verified, attempted, sessions = Counter(), set(), {}, set(), {}
    device = frida.get_local_device()

    def receive(pid, message, data):
        with lock:
            if message.get("type") == "error":
                errors.add("agent_error")
                return
            if data or message.get("type") != "send":
                return
            event = safe_event(message.get("payload"))
            if event is None or sum(counts.values()) >= 1000:
                return
            counts[event["event"]] += 1
            stream.write(json.dumps({"pid": pid, **event}, ensure_ascii=False) + "\n")
            stream.flush()

    print("正在等待官方客户端。核对成功后，在账号页登录同一账号；已登录时可重新登录一次。", flush=True)
    deadline = time.monotonic() + args.duration
    try:
        while time.monotonic() < deadline:
            for process in device.enumerate_processes():
                if process.name.lower() != PROCESS_NAME or process.pid in attempted:
                    continue
                attempted.add(process.pid)
                session = None
                try:
                    session = device.attach(process.pid)
                    agent = session.create_script(source)
                    agent.on("message", lambda message, data, pid=process.pid: receive(pid, message, data))
                    agent.load()
                    profile = agent.exports_sync.inspect_profile()
                    path = Path(profile.get("path", ""))
                    if path.name.lower() != PROCESS_NAME or not 0 < path.stat().st_size <= 128 * 1024 * 1024:
                        raise ValueError("invalid executable path")
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    if not profile_matches(profile, digest):
                        errors.add("process_version_mismatch")
                        session.detach()
                        continue
                    if not agent.exports_sync.install():
                        raise RuntimeError("hook installation rejected")
                    sessions[process.pid] = (session, agent)
                    verified[str(process.pid)] = digest
                    print("已核对官方客户端。现在进行账号登录，记录仅保存字段格式和返回码。", flush=True)
                except Exception:
                    errors.add("attach_failed")
                    if session is not None:
                        try: session.detach()
                        except Exception: pass
            time.sleep(.25)
    except KeyboardInterrupt:
        pass
    finally:
        for session, agent in sessions.values():
            try: session.detach()
            except Exception: pass
        with lock:
            stream.close()
            summary = {"events": dict(counts), "errors": sorted(errors), "verified_processes": verified,
                "raw_values_saved": False, "account_files_read": False, "active_requests_created": False}
        (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"saved": str(output), "events": summary["events"], "errors": summary["errors"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
