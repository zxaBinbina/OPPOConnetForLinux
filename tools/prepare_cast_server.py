#!/usr/bin/env python3
"""Fetch the optional, version-pinned scrcpy server locally. Never invokes ADB."""
import argparse
import hashlib
import os
from pathlib import Path
import tempfile
from urllib.request import urlopen

NAME = "scrcpy-server-v5.2"
SHA256 = "24c077cb675b72adfa759e9d46a561585201a999fba172e196de85c71aae7e56"
URL = f"https://github.com/Genymobile/scrcpy/releases/download/v5.2/{NAME}"
TARGET = Path(__file__).resolve().parents[1] / "work/cast-tools" / NAME


def verified(data):
    return hashlib.sha256(data).hexdigest() == SHA256


def prepare(source=None, *, target=TARGET):
    if target.is_file() and verified(target.read_bytes()):
        return
    with (source.open("rb") if source else urlopen(URL, timeout=40)) as stream:
        data = stream.read(2 * 1024 * 1024)
    if not verified(data):
        raise ValueError("scrcpy 5.2 校验失败，未安装")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        new = Path(directory) / NAME
        new.write_bytes(data)
        new.chmod(0o600)
        os.replace(new, target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-file", type=Path, help="使用已经下载的官方 scrcpy-server-v5.2")
    args = parser.parse_args()
    try:
        prepare(args.from_file)
    except (OSError, ValueError) as error:
        raise SystemExit(str(error))
    print(f"已校验 scrcpy 5.2 投屏服务端，保存于 {TARGET}。未连接手机。")
