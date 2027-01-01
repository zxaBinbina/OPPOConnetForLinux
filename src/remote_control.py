"""Linux remote-desktop status and control helpers (KDE KRdp + ExpandCast)."""
from __future__ import annotations

import shutil
import socket
import subprocess
from pathlib import Path
import json
import os
import secrets
import tempfile


REMOTE_DEFAULTS = {"enabled": False, "allow_password": True, "lock_after_end": True, "password": "",
                   "share_directory": "", "share_identity": "", "clipboard": False, "unlock_prompt": False,
                   "privacy_screen": False}


class RemoteSettingsStore:
    """Remote settings do not share a file with phone cast preferences."""

    def __init__(self, config_dir: Path):
        self.path = config_dir / "remote-control.json"

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("settings object")
        except (OSError, ValueError):
            data = {}
        return {key: data.get(key, value) if isinstance(data.get(key, value), type(value)) else value
                for key, value in REMOTE_DEFAULTS.items()}

    def save(self, **changes) -> dict:
        data = self.load()
        if "share_identity" in changes:
            raise ValueError("共享文件夹标识由系统生成")
        if "share_directory" in changes:
            data["share_identity"] = ""
        if changes.get("share_directory"):
            from remote_library import RemoteLibrary
            try:
                with RemoteLibrary(changes["share_directory"]) as library:
                    data["share_identity"] = library.identity
            except OSError as error:
                raise ValueError("共享目录不可用，请选择有读取权限的普通文件夹") from error
        for key, value in changes.items():
            if key not in REMOTE_DEFAULTS or not isinstance(value, type(REMOTE_DEFAULTS[key])):
                raise ValueError("invalid remote setting")
            data[key] = value
        if data["enabled"] and not data["password"]:
            data["password"] = "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(8))
        if data["password"] and (not 6 <= len(data["password"]) <= 32
                                 or not data["password"].isascii() or not data["password"].isalnum()):
            raise ValueError("连接密码须为 6–32 位字母或数字")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(prefix=self.path.name + ".", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(data, ensure_ascii=False))
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return data


def _systemd_user_active(unit: str) -> bool:
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return res.returncode == 0 and res.stdout.strip() == "active"
    except OSError:
        return False


def _tcp_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def detect_remote_control_status(local_ip: str = "", *, unit_checker=_systemd_user_active,
                                 port_checker=_tcp_port_open) -> dict:
    """Return current Linux remote desktop readiness for the UI."""
    krdp_unit = "app-org.kde.krdpserver.service"
    krdp_installed = bool(shutil.which("krdpserver"))
    krdp_active = unit_checker(krdp_unit) if krdp_installed else False
    rdp_port_open = port_checker("127.0.0.1", 3389) if krdp_active else False
    address = f"{local_ip}:3389" if local_ip else "本机局域网IP:3389"
    return {
        "krdp_installed": krdp_installed,
        "krdp_active": krdp_active,
        "rdp_port_open": rdp_port_open,
        "rdp_address": address,
        "has_kcm": bool(shutil.which("kcmshell6")),
    }


def set_krdp_running(enable: bool) -> tuple[bool, str]:
    """Start or stop KDE KRdp user service without requiring administrator privileges."""
    action = "start" if enable else "stop"
    try:
        res = subprocess.run(
            ["systemctl", "--user", action, "app-org.kde.krdpserver.service"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            return True, "KDE 远程桌面服务已启动" if enable else "KDE 远程桌面服务已停止"
        detail = (res.stderr or res.stdout or "").strip() or f"退出码 {res.returncode}"
        return False, f"操作 KDE 远程桌面失败：{detail}"
    except OSError as error:
        return False, f"无法调用 systemctl：{error}"


def open_krdp_settings() -> tuple[bool, str]:
    """Open KDE Plasma Remote Desktop settings module."""
    if not shutil.which("kcmshell6"):
        return False, "未找到 KDE 系统设置工具 kcmshell6"
    try:
        subprocess.Popen(["kcmshell6", "kcm_krdpserver"], start_new_session=True)
        return True, "已打开 KDE 远程桌面设置"
    except OSError as error:
        return False, f"无法打开 KDE 远程桌面设置：{error}"
