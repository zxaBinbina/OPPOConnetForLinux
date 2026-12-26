#!/usr/bin/env python3
"""Passive LAN protocol diagnostics for this computer's official devicespace.exe."""
from pathlib import Path
import argparse
from collections import Counter
import hashlib
import json
import os
import struct
import sys
import threading
import time

PROCESS_NAME = "devicespace.exe"
PROFILE_SHA256 = "ffc6afcce147b9fe0e9aedb9566c10132a41b300347a2f30aa6ce7bda2fa3ef6"
PORTS = {10150, 10151, 10152, 10153, 10155, 10502}
MAX_SAMPLE = 65536
LIMIT = 64 * 1024 * 1024
HEADER = struct.Struct("<II")
OPERATIONS = {"send", "recv", "sendto", "recvfrom", "WSASend", "WSARecv", "WSASendTo", "WSARecvFrom"}


def profile_matches(profile, digest):
    return (profile.get("name", "").lower() == PROCESS_NAME
            and profile.get("platform") == "windows" and profile.get("architecture") == "x64"
            and digest == PROFILE_SHA256)


def sample_allowed(metadata, data):
    if (metadata.get("event") != "sample" or metadata.get("operation") not in OPERATIONS
            or metadata.get("direction") not in {"tx", "rx"} or not 0 < len(data) <= MAX_SAMPLE):
        return False
    endpoints = [metadata.get("local"), metadata.get("peer")]
    return any(isinstance(endpoint, dict) and endpoint.get("port") in PORTS for endpoint in endpoints)


class TraceWriter:
    """Bound the complete record, not just its body, and keep streams independent."""
    def __init__(self, stream, limit=LIMIT):
        self.stream = stream
        self.limit = limit
        self.lock = threading.Lock()
        self.closed = False
        self.bytes = self.samples = self.skipped = 0
        self.operations = Counter()
        self.streams = Counter()

    def write(self, pid, metadata, data):
        data = data or b""
        if not sample_allowed(metadata, data):
            return False
        metadata = {**metadata, "pid": pid, "stream": f"{pid}:{metadata.get('socket', '')}:{metadata['direction']}"}
        serialized = json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(serialized) > 8192:
            return False
        size = HEADER.size + len(serialized) + len(data)
        with self.lock:
            if self.closed:
                return False
            if self.bytes + size > self.limit:
                self.skipped += 1
                return False
            # Keep the record together and visible when the directory is copied
            # during recording. An interrupted OS write can still leave a tail.
            self.stream.write(HEADER.pack(len(serialized), len(data)) + serialized + data)
            self.stream.flush()
            self.bytes += size
            self.samples += 1
            self.operations[metadata["operation"]] += 1
            self.streams[metadata["stream"]] += 1
        return True

    def close(self):
        with self.lock:
            self.closed = True
            self.stream.close()

    def summary(self):
        with self.lock:
            return {"bytes": self.bytes, "samples": self.samples, "skipped_samples": self.skipped,
                    "operations": dict(self.operations), "stream_count": len(self.streams)}


class RecordReadError(ValueError):
    """Report a corrupt boundary without including metadata or payload values."""
    def __init__(self, reason, offset, **lengths):
        super().__init__(reason)
        self.details = {"reason": reason, "offset": offset, **lengths}


def records(path):
    """Read bounded local records; no payload values are printed by the recorder."""
    with Path(path).open("rb") as stream:
        while True:
            offset = stream.tell()
            header = stream.read(HEADER.size)
            if not header:
                break
            if len(header) != HEADER.size:
                raise RecordReadError("truncated record header", offset, header_bytes=len(header))
            metadata_length, data_length = HEADER.unpack(header)
            if not 0 < metadata_length <= 8192 or not 0 < data_length <= MAX_SAMPLE:
                raise RecordReadError("record limit exceeded", offset,
                                      metadata_length=metadata_length, data_length=data_length)
            metadata, data = stream.read(metadata_length), stream.read(data_length)
            if len(metadata) != metadata_length or len(data) != data_length:
                raise RecordReadError("truncated record", offset,
                                      metadata_length=metadata_length, data_length=data_length,
                                      metadata_bytes=len(metadata), data_bytes=len(data))
            try:
                value = json.loads(metadata)
            except (ValueError, UnicodeError):
                raise RecordReadError("invalid record metadata", offset) from None
            if not isinstance(value, dict):
                raise RecordReadError("invalid record metadata", offset)
            yield value, data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration", type=int, default=180)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    source = Path(__file__).with_name("windows_seamless_agent.js").read_text(encoding="utf-8")
    if not 15 <= args.duration <= 300:
        raise SystemExit("duration must be between 15 and 300 seconds")
    if args.check:
        print(json.dumps({"script": bool(source), "process": PROCESS_NAME, "sha256": PROFILE_SHA256,
                          "ports": sorted(PORTS), "duration": args.duration, "passive": True}))
        return
    if sys.platform != "win32":
        raise SystemExit("请在本机 Windows 虚拟机中运行；此脚本只记录官方客户端的局域网通信。")
    try:
        import frida
    except ImportError:
        raise SystemExit('请先运行：py -3 -m pip install "frida>=17,<18"')
    destination = args.output or Path.cwd() / time.strftime("seamless-trace-%Y%m%d-%H%M%S")
    destination.mkdir(parents=True, exist_ok=False, mode=0o700)
    fd = os.open(destination / "seamless-buffers.bin", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    stream = os.fdopen(fd, "wb")
    writer = TraceWriter(stream)
    lock = threading.Lock()
    errors, diagnostics, verified, hooks, events = set(), [], {}, set(), Counter()
    attempted, sessions = set(), {}
    device = frida.get_local_device()

    def receive(pid, message, data):
        if message.get("type") == "error":
            with lock:
                errors.add("agent_error")
                if len(diagnostics) < 100:
                    diagnostics.append({key: str(message.get(key, ""))[:4096] for key in
                                        ("description", "stack", "fileName", "lineNumber")})
            return
        metadata = message.get("payload")
        if message.get("type") != "send" or not isinstance(metadata, dict):
            return
        if metadata.get("event") == "sample":
            writer.write(pid, metadata, data)
            return
        event = metadata.get("event")
        with lock:
            if event in {"api_hooked", "api_unavailable", "hook_error", "agent_budget_reached",
                         "overlapped_reused", "pending_budget_reached", "pending_expired", "buffer_unreadable"}:
                events[event] += 1
            if event == "api_hooked" and isinstance(metadata.get("operation"), str):
                hooks.add(metadata["operation"])
            if event == "hook_error":
                errors.add("hook_install_failed")

    deadline = time.monotonic() + args.duration
    print("正在等待官方 devicespace.exe。保持已有连接，开始记录后关闭再打开手机 Wi-Fi，触发自动重连。", flush=True)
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
                    agent.load()  # No hooks are installed until the profile is checked below.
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
                    print("已核对官方客户端，正在被动记录指定局域网端口。", flush=True)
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
        writer.close()
        with lock:
            summary = {**writer.summary(), "duration": args.duration, "process": PROCESS_NAME,
                       "ports": sorted(PORTS), "verified_processes": verified, "api_hooks": sorted(hooks),
                       "events": dict(events), "errors": sorted(errors), "raw_content_published": False,
                       "account_files_read": False, "active_connections_created": False}
        (destination / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        if diagnostics:
            (destination / "agent-errors.json").write_text(json.dumps(diagnostics, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"saved": str(destination), "samples": summary["samples"], "bytes": summary["bytes"],
                          "errors": summary["errors"]}, ensure_ascii=False), flush=True)
    if not writer.samples:
        raise SystemExit("没有取得局域网协议样本；请查看 summary.json 的进程版本和附加结果。")


if __name__ == "__main__":
    main()
