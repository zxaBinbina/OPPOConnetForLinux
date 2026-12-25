#!/usr/bin/env python3
"""Record only official remote-process protocol buffers for a short Windows test."""
from pathlib import Path
import argparse
import hashlib
import json
import os
import queue
import struct
import sys
import threading
import time

PROFILES = {
    "sl-net-p2p.dll": "127719afccfa30dd55075dd5af0ead38f3a5b101f998cc5fc9cbe80608ce42e2",
    "slsdk.dll": "3410e89f7d19f63a05ec7d34af8064e5bd6b2ab74110c6386d83778b125378ed",
    "sl-client-desktop.dll": "9721425624bf8e1fb6c5a13a7ae331f0de6719adc1a24c1ef23999fcb4bcbd88",
    "sl-client-ortc.dll": "5a62e5ca0c70a736d46ca207bd40b6bb386b4b88aedb21bf6261c3ccdb5d0c4e",
}
PROCESS_NAMES = {"oplus_remote_service.exe", "sldesktopagent.exe"}
LIMIT = 64 * 1024 * 1024
RECORD_HEADER = struct.Struct("<II")
BULK_OPERATIONS = {"aes_encrypt", "aes_decrypt", "chacha_encrypt", "chacha_decrypt",
                   "desktop_send_buffer", "ortc_channel_send"}


class TraceBudget:
    """Reserve part of the file for input and control after video fills its budget."""
    def __init__(self, limit=LIMIT, bulk_limit=48 * 1024 * 1024):
        self.limit, self.bulk_limit = limit, min(limit, bulk_limit)
        self.bytes = self.bulk_bytes = self.skipped = 0

    def reserve(self, size, *, bulk):
        if self.bytes + size > self.limit or bulk and self.bulk_bytes + size > self.bulk_limit:
            self.skipped += 1
            return False
        self.bytes += size
        if bulk:
            self.bulk_bytes += size
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration", type=int, default=120)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    source = Path(__file__).with_name("windows_remote_agent.js").read_text(encoding="utf-8")
    if args.check:
        print(json.dumps({"script": True, "profiles": list(PROFILES), "duration": args.duration,
                          "processes": sorted(PROCESS_NAMES)}))
        return
    if sys.platform != "win32":
        raise SystemExit("请在 Windows 虚拟机中运行；此脚本不连接或修改其他电脑。")
    try:
        import frida
    except ImportError:
        raise SystemExit('请先运行：py -3 -m pip install "frida>=17,<18"')
    if not 15 <= args.duration <= 300:
        raise SystemExit("duration must be between 15 and 300 seconds")
    destination = args.output or Path.cwd() / time.strftime("remote-trace-%Y%m%d-%H%M%S")
    destination.mkdir(parents=True, exist_ok=False, mode=0o700)
    output = destination / "remote-buffers.bin"
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    stream = os.fdopen(fd, "wb")
    lock = threading.Lock()
    events = queue.Queue()
    counts = {}
    state = {"bytes": 0, "samples": 0, "module_verified": {}, "errors": [], "bulk_budget_processes": []}
    agent_errors = []
    budget = TraceBudget()
    sessions, agents = {}, {}
    device = frida.get_local_device()

    def receive(pid, message, data):
        if message.get("type") == "error":
            with lock:
                if "agent_error" not in state["errors"]:
                    state["errors"].append("agent_error")
                # Preserve bounded diagnostics locally, never in the console.
                if len(agent_errors) < 100:
                    agent_errors.append({key: message.get(key) for key in
                                         ("description", "stack", "fileName", "lineNumber", "columnNumber")})
            return
        if message.get("type") != "send" or not isinstance(message.get("payload"), dict):
            return
        metadata = {**message["payload"], "pid": pid}
        if metadata.get("event") == "bulk_budget_reached" and pid not in state["bulk_budget_processes"]:
            state["bulk_budget_processes"].append(pid)
        if metadata.get("event") == "hook_error":
            state["errors"].append("hook_install_failed")
        if metadata.get("event") == "module":
            events.put((pid, metadata))
            return
        serialized = json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        data = data or b""
        with lock:
            size = RECORD_HEADER.size + len(serialized) + len(data)
            if not budget.reserve(size, bulk=metadata.get("operation") in BULK_OPERATIONS):
                return
            stream.write(RECORD_HEADER.pack(len(serialized), len(data)))
            stream.write(serialized)
            stream.write(data)
            state["bytes"] += size
            if data:
                state["samples"] += 1
                operation = metadata.get("operation", "unknown")
                counts[operation] = counts.get(operation, 0) + 1

    def validate(pid, module):
        name = module["name"].lower()
        if name not in PROFILES or pid not in agents:
            return
        try:
            digest = hashlib.sha256(Path(module["path"]).read_bytes()).hexdigest()
        except OSError:
            state["errors"].append("module_unreadable")
            return
        if digest != PROFILES[name]:
            state["errors"].append("module_version_mismatch:" + name)
            return
        if agents[pid].exports_sync.install(module["name"]):
            state["module_verified"][str(pid) + ":" + name] = digest
            print("已核对并开始记录：" + name, flush=True)

    deadline = time.monotonic() + args.duration
    print("正在等待官方远控进程。请在手机上连接这台 Windows 电脑。", flush=True)
    try:
        while time.monotonic() < deadline:
            for process in device.enumerate_processes():
                if process.name.lower() not in PROCESS_NAMES or process.pid in sessions:
                    continue
                try:
                    session = device.attach(process.pid)
                    agent = session.create_script(source)
                    agent.on("message", lambda message, data, pid=process.pid: receive(pid, message, data))
                    sessions[process.pid], agents[process.pid] = session, agent
                    agent.load()
                    for module in agent.exports_sync.inspect_modules():
                        validate(process.pid, module)
                    print("已附加远控进程：" + process.name, flush=True)
                except Exception:
                    state["errors"].append("attach_failed")
            while not events.empty():
                pid, module = events.get_nowait()
                validate(pid, module)
            time.sleep(.25)
    except KeyboardInterrupt:
        pass
    finally:
        for session in sessions.values():
            try:
                session.detach()
            except Exception:
                pass
        stream.close()
        state.update(operations=counts, duration=args.duration, profiles=list(PROFILES),
                     errors=sorted(set(state["errors"])), bulk_bytes=budget.bulk_bytes,
                     skipped_samples=budget.skipped)
        summary = destination / "summary.json"
        summary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        if agent_errors:
            (destination / "agent-errors.json").write_text(
                json.dumps(agent_errors[:100], ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"saved": str(destination), "samples": state["samples"], "bytes": state["bytes"],
                          "errors": state["errors"]}, ensure_ascii=False), flush=True)
    if not state["samples"]:
        raise SystemExit("没有取得协议缓冲区；请检查上面的进程附加或版本错误。")


if __name__ == "__main__":
    main()
