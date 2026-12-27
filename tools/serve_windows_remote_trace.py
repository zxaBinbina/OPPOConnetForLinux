#!/usr/bin/env python3
"""Deliver the trace kit and receive one result ZIP over the local VM bridge."""
from pathlib import Path, PurePosixPath
from http.server import BaseHTTPRequestHandler, HTTPServer
import argparse
import io
import ipaddress
import json
import os
import time
import zipfile

root = Path(__file__).resolve().parents[1]
MAX_UPLOAD = 72 * 1024 * 1024
FILES = {"remote-buffers.bin": 64 * 1024 * 1024, "summary.json": 4 * 1024 * 1024,
         "agent-errors.json": 4 * 1024 * 1024}


def save_result(payload: bytes, output: Path) -> Path:
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        members = {}
        for info in archive.infolist():
            path = PurePosixPath(info.filename.replace("\\", "/"))
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("invalid result path")
            if info.is_dir():
                continue
            if (path.name not in FILES or path.name in members or info.flag_bits & 1
                    or not 0 <= info.file_size <= FILES[path.name]):
                raise ValueError("invalid result member")
            members[path.name] = info
        if not {"summary.json", "remote-buffers.bin"} <= members.keys():
            raise ValueError("incomplete result")
        if sum(info.file_size for info in members.values()) > MAX_UPLOAD:
            raise ValueError("result limit exceeded")
        destination = output / (time.strftime("%H%M%S") + f"-{time.time_ns() % 1000000:06d}")
        destination.mkdir(parents=True, mode=0o700, exist_ok=False)
        for name, info in members.items():
            data = archive.read(info)
            if len(data) != info.file_size:
                raise ValueError("inconsistent result size")
            fd = os.open(destination / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
        fd = os.open(destination / "result.zip", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
    return destination


def serve(package: Path, output: Path, bind: str, client: str, port: int, timeout: int):
    state = {"received": None}
    output.mkdir(parents=True, exist_ok=True, mode=0o700)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def allowed(self):
            return self.client_address[0] in (client, bind)

        def reply(self, code, data=b"", content_type="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            if not self.allowed() or self.path != "/windows-remote-trace.zip":
                self.reply(404)
                return
            self.reply(200, package.read_bytes(), "application/zip")
            if self.command == "GET":
                print(json.dumps({"event": "downloaded"}), flush=True)

        def do_POST(self):
            if not self.allowed() or self.path != "/upload":
                self.reply(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= MAX_UPLOAD:
                    raise ValueError("invalid upload length")
                self.connection.settimeout(30)
                payload = self.rfile.read(length)
                if len(payload) != length:
                    raise ValueError("incomplete upload")
                destination = save_result(payload, output)
            except (ValueError, OSError, zipfile.BadZipFile, RuntimeError):
                self.reply(400, b'{"saved":false}')
                return
            state["received"] = str(destination)
            self.reply(200, b'{"saved":true}')
            print(json.dumps({"event": "received", "directory": str(destination)}), flush=True)

    with HTTPServer((bind, port), Handler) as server:
        server.timeout = .5
        print(json.dumps({"event": "ready", "download": f"http://{bind}:{port}/windows-remote-trace.zip",
                          "return_url": f"http://{bind}:{port}/upload", "timeout_seconds": timeout}), flush=True)
        deadline = time.monotonic() + timeout
        while state["received"] is None and time.monotonic() < deadline:
            server.handle_request()
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", required=True)
    parser.add_argument("--client", required=True)
    parser.add_argument("--port", type=int, default=29355)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--package", type=Path, default=root / "dist/windows-remote-trace.zip")
    parser.add_argument("--output", type=Path, default=root / "work/windows-remote-runtime/20261227")
    args = parser.parse_args()
    for value in (args.bind, args.client):
        address = ipaddress.IPv4Address(value)
        if not address.is_private or address.is_unspecified:
            parser.error("only local private VM addresses are supported")
    if not 1 <= args.port <= 65535 or not 60 <= args.timeout <= 3600:
        parser.error("invalid delivery port or timeout")
    print(json.dumps(serve(args.package, args.output, args.bind, args.client, args.port, args.timeout)), flush=True)


if __name__ == "__main__":
    main()
