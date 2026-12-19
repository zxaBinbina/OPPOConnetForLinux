"""Linux remote-desktop status and control helpers (KDE KRdp + ExpandCast)."""
from __future__ import annotations

import shutil
import socket
import subprocess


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
