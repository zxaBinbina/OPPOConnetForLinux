#!/usr/bin/env python3
"""Use Fedora development files in a local sysroot without installing packages."""
from pathlib import Path
import platform
import shutil
import subprocess

root = Path(__file__).resolve().parents[1]
sysroot = root / "work/native-sysroot"
rpm_dir = root / "work/native-rpms"

if subprocess.run(["pkg-config", "--exists", "gstreamer-app-1.0"], check=False).returncode == 0:
    raise SystemExit(0)
if not shutil.which("dnf") or not shutil.which("bsdtar"):
    raise SystemExit("需要 GStreamer app 开发文件；请安装对应开发包或提供本地 pkg-config 路径。")
arch = platform.machine()
rpm_dir.mkdir(parents=True, exist_ok=True)
sysroot.mkdir(parents=True, exist_ok=True)
rpms = list(rpm_dir.glob(f"gstreamer1-plugins-base-devel-*.{arch}.rpm"))
if not rpms:
    subprocess.run(["dnf", "download", f"--arch={arch}", f"--destdir={rpm_dir}",
                    "gstreamer1-plugins-base-devel"], check=True)
    rpms = list(rpm_dir.glob(f"gstreamer1-plugins-base-devel-*.{arch}.rpm"))
if not rpms:
    raise SystemExit(f"没有找到 {arch} 的 GStreamer 开发 RPM。")
subprocess.run(["bsdtar", "-xf", str(sorted(rpms)[-1]), "-C", str(sysroot)], check=True)
for path in (sysroot / "usr/lib64").glob("*.so"):
    if path.is_symlink() and not path.exists():
        runtime = Path("/usr/lib64") / path.readlink().name
        if runtime.exists():
            path.unlink()
            path.symlink_to(runtime)
print(f"GStreamer 开发文件已准备在 {sysroot}；系统软件包未更改。")
