#!/usr/bin/env python3
"""Inspect the supplied O+ Connect package without executing its programs."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import socket
import struct
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "work"
REPORTS = ROOT / "reports"


def safe_path(root, name):
    relative = PurePosixPath(name)
    windows = PureWindowsPath(name)
    # ASAR includes a few generated regex names with literal backslashes.
    # Keep those valid Linux filenames, while rejecting traversal on either OS.
    if (relative.is_absolute() or ".." in relative.parts
            or windows.drive or windows.root or ".." in windows.parts):
        raise ValueError(f"Unsafe archive path: {name!r}")
    target = root.joinpath(*relative.parts)
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Archive path escapes output directory: {name!r}")
    return target


def asar_entries(header, prefix=""):
    for name, item in header.get("files", {}).items():
        path = prefix + name
        if "files" in item:
            yield from asar_entries(item, path + "/")
        else:
            yield path, item


def unpack_asar(archive, output):
    output.mkdir(parents=True, exist_ok=True)
    with archive.open("rb") as stream:
        raw = stream.read(16)
        if len(raw) != 16:
            raise ValueError("Truncated ASAR header")
        size_size, header_size, _, json_size = struct.unpack("<4I", raw)
        total = archive.stat().st_size
        if size_size != 4 or not 0 < json_size <= header_size - 8 < total:
            raise ValueError("Invalid ASAR header lengths")
        header = json.loads(stream.read(json_size))
        data_start = 8 + header_size
        count = 0
        for name, item in asar_entries(header):
            target = safe_path(output, name)
            if "link" in item:
                raise ValueError(f"ASAR links are unsupported: {name}")
            if item.get("unpacked"):
                source = safe_path(Path(str(archive) + ".unpacked"), name)
                payload = source.read_bytes()
            else:
                offset, size = int(item["offset"]), int(item["size"])
                if offset < 0 or size < 0 or data_start + offset + size > total:
                    raise ValueError(f"Invalid ASAR data range: {name}")
                stream.seek(data_start + offset)
                payload = stream.read(size)
                if len(payload) != size:
                    raise ValueError(f"Truncated ASAR entry: {name}")
            integrity = item.get("integrity", {})
            if integrity.get("algorithm") == "SHA256":
                if hashlib.sha256(payload).hexdigest() != integrity["hash"]:
                    raise ValueError(f"ASAR integrity check failed: {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            count += 1
    return count


def recover_sources():
    output = WORK / "sources"
    index = {}
    for sourcemap in sorted((WORK / "asar" / "js").glob("*.map")):
        data = json.loads(sourcemap.read_text())
        for source, content in zip(data.get("sources", []), data.get("sourcesContent", [])):
            prefix = "webpack://OplusConnect/./src/"
            if not source.startswith(prefix) or not content:
                continue
            # Query variants generally contain loader wrappers, not application code.
            relative = source[len(prefix):]
            if "?" in relative:
                continue
            target = safe_path(output, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
            index[relative] = str(sourcemap.relative_to(ROOT))
    REPORTS.mkdir(exist_ok=True)
    (REPORTS / "source-map-index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2) + "\n"
    )
    return len(index)


def prepare(installer):
    if not shutil.which("7z"):
        raise RuntimeError("7z is required; on Fedora install the 7zip package")
    windows = WORK / "windows"
    windows.mkdir(parents=True, exist_ok=True)
    logs = ROOT / "logs"
    logs.mkdir(exist_ok=True)
    with (logs / "extract.log").open("w") as log:
        subprocess.run(["7z", "x", "-y", f"-o{windows}", str(installer)],
                       stdout=log, stderr=subprocess.STDOUT, check=True)
    count = unpack_asar(windows / "resources" / "app.asar", WORK / "asar")
    sources = recover_sources()
    print(f"Extracted {count} ASAR entries; recovered {sources} application source-map entries.")
    print("Native binaries remain Windows binaries; this step does not port them.")


def analyze():
    app = WORK / "asar"
    if not (app / "package.json").exists():
        raise RuntimeError("Run prepare first")
    package = json.loads((app / "package.json").read_text())
    language = next((app / "js").glob("lang-zh-CN-js.*.js"))
    strings = dict(re.findall(r'([A-Za-z_][\w]*):"((?:[^"\\]|\\.)*)"', language.read_text()))
    REPORTS.mkdir(exist_ok=True)
    (REPORTS / "zh-CN-strings.tsv").write_text(
        "\n".join(f"{key}\t{value}" for key, value in strings.items()) + "\n"
    )
    binaries = ["O+Connect.exe", "resources/neon-bridge/index.node",
                "daemon/devicespace.exe", "daemon/pantaChannelService.exe",
                "daemon/oplus_remote_service.exe", "daemon/slsdk.dll",
                "app_process/phoneCast.exe", "app_process/screenshare.exe"]
    imports = {}
    for relative in binaries:
        path = WORK / "windows" / relative
        result = subprocess.run(["objdump", "-p", str(path)], capture_output=True,
                                text=True, check=True)
        imports[relative] = sorted(set(re.findall(r"DLL Name:\s*(\S+)", result.stdout)))
    installer = next(iter(sorted(ROOT.glob("OppoConnectSetup_*.exe"))), None)
    digest = None
    if installer:
        with installer.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    inventory = {"version": package["version"], "main": package["main"],
                 "installer_sha256": digest, "language_keys": len(strings),
                 "native_imports": imports,
                 "scope": "Static package inventory; device functionality has not been verified"}
    (REPORTS / "inventory.json").write_text(
        json.dumps(inventory, ensure_ascii=False, indent=2) + "\n"
    )
    print(f"O+ Connect {package['version']}: {len(strings)} unique Chinese language keys.")
    print(f"Inventory: {REPORTS / 'inventory.json'}")


def doctor():
    checks = {name: shutil.which(name) for name in ["7z", "objdump", "wine", "wineboot", "wineserver", "node"]}
    checks["desktop_environment"] = {
        key: os.environ.get(key) for key in ["DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR"]
    }
    path = Path(f"/tmp/oppo-connect-doctor-{os.getpid()}.sock")
    test_socket = socket.socket(socket.AF_UNIX)
    try:
        test_socket.bind(str(path))
        checks["local_socket"] = "OK"
    except OSError as error:
        checks["local_socket"] = str(error)
    finally:
        test_socket.close()
        if path.exists():
            path.unlink()
    print(json.dumps(checks, ensure_ascii=False, indent=2))
    if checks["local_socket"] != "OK":
        print("Wine cannot initialize in this execution environment.", file=sys.stderr)
        return 1
    if not any(checks["desktop_environment"].values()):
        print("No desktop session is available to this process.", file=sys.stderr)
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "analyze", "doctor"])
    parser.add_argument("--installer", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            installer = args.installer or next(iter(sorted(ROOT.glob("OppoConnectSetup_*.exe"))), None)
            if not installer:
                raise RuntimeError("No OppoConnectSetup installer found")
            prepare(installer.resolve())
        elif args.command == "analyze":
            analyze()
        else:
            return doctor()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
