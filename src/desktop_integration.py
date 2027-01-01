"""Per-user desktop integration. All writes to autostart require an explicit opt-in."""
import os
from pathlib import Path
import shutil
import stat
import tempfile

from app_metadata import APP_ID, APP_NAME, APP_NAME_EN

LAUNCHER = Path(__file__).resolve().parents[1] / "scripts/run-native.sh"
OWNER = "X-Oppo-Connect-Linux-Managed=true"


def desktop_argument(path):
    """Quote one Desktop Entry Exec argument, including the two escaping passes."""
    name = str(path)
    if any(ord(c) < 32 for c in name):
        raise ValueError("项目路径含有桌面入口不支持的控制字符")
    escaped = "".join("\\" + c if c in '\\"$\x60' else c for c in name)
    return '"' + escaped.replace("\\", "\\\\").replace("%", "%%") + '"'


def autostart_path():
    base = Path(os.environ.get("XDG_CONFIG_HOME") or "")
    if not base.is_absolute():
        base = Path.home() / ".config"
    return base / "autostart" / f"{APP_ID}.desktop"


def autostart_state():
    """Return (enabled, conflict) without guessing ownership from the filename."""
    path = autostart_path()
    try:
        entry = path.lstat()
        if not stat.S_ISREG(entry.st_mode) or entry.st_size > 32768:
            return False, True
        lines = path.read_text(encoding="utf-8").splitlines()
        if OWNER not in lines:
            return False, True
        enabled = f"Exec={desktop_argument(LAUNCHER)} --autostart" in lines
        return enabled and "Hidden=true" not in lines and "X-GNOME-Autostart-enabled=false" not in lines, False
    except FileNotFoundError:
        return False, False
    except (OSError, ValueError):
        return False, True


def set_autostart(enabled):
    path = autostart_path()
    active, conflict = autostart_state()
    if conflict:
        raise ValueError("自启动目录已有同名外部条目，未更改")
    if not enabled:
        path.unlink(missing_ok=True)
        return
    if active:
        return
    if not LAUNCHER.is_file() or not os.access(LAUNCHER, os.X_OK):
        raise ValueError("未找到可执行的客户端启动脚本")
    entry = f"""[Desktop Entry]
Type=Application
Name={APP_NAME_EN}
Name[zh_CN]={APP_NAME}
Exec={desktop_argument(LAUNCHER)} --autostart
Terminal=false
StartupNotify=false
{OWNER}
"""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        new = Path(tmp) / path.name
        new.write_text(entry, encoding="utf-8")
        new.chmod(0o600)
        if path.exists() and not autostart_state()[1]:
            new.replace(path)
        else:
            os.link(new, path)


def display_settings_command():
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").casefold().split(":")
    kde = [("kcmshell6", ["kcm_kscreen"]), ("systemsettings", ["kcm_kscreen"]),
           ("kcmshell5", ["kcm_kscreen"])]
    choices = {"gnome": [("gnome-control-center", ["display"])],
               "xfce": [("xfce4-display-settings", [])],
               "cinnamon": [("cinnamon-settings", ["display"])],
               "mate": [("mate-display-properties", [])],
               "kde": kde}
    candidates = next((choices[k] for k in desktop if k in choices), kde + choices["gnome"])
    for executable, args in candidates:
        if program := shutil.which(executable):
            return program, args
    return None


def sound_command():
    """Use the active desktop theme before falling back to freedesktop sounds."""
    canberra = shutil.which("canberra-gtk-play")
    if canberra:
        return canberra, ["--id=device-added", "--description=OPPO Connect"]
    player = shutil.which("paplay") or shutil.which("pw-play")
    sample = Path("/usr/share/sounds/freedesktop/stereo/device-added.oga")
    if player and sample.is_file():
        return player, [str(sample)]
    return None


if __name__ == "__main__":
    import sys
    if sys.argv[1:] != ["--remove-autostart"]:
        raise SystemExit("用法：desktop_integration.py --remove-autostart")
    if not autostart_state()[1]:
        set_autostart(False)
