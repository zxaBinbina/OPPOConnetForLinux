#!/usr/bin/env python3
"""Copy selected official artwork from the user's local package, outside Git."""
from pathlib import Path
import shutil

root = Path(__file__).resolve().parents[1]
source = root / "work/asar/assets"
target = root / "dist/native-assets"
target.mkdir(parents=True, exist_ok=True)
names = {
    "logo.png": source / "qrcodelogo.png",
    "devices.png": source / "connecthistoricaldevice_icon.png",
    "devices-connected.png": source / "islogin_connecthistoricaldevice_icon.png",
    "OPPOSans.ttf": root / "work/asar/fonts/OPPO Sans 4.0 SC.e7356455.ttf",
    "folder.png": source / "icon/folder.png",
    "file.png": source / "icon/file.png",
    "xiaobu.png": source / "icon/xiaobu.png",
}
for name, original in {
    "rc-off": "rc_computer_illustration_off",
    "rc-connectable": "rc_computer_illustration_connectable",
    "rc-connected": "rc_computer_illustration_connected",
    "rc-copy": "copy", "rc-edit": "edit_pen",
    "rc-password-view": "password_view", "rc-password-hidden": "password_hidden",
}.items():
    names[f"{name}.png"] = source / "rcicon" / f"{original}.png"
for name in ["sidebar_device_manager", "sidebar_sticky_notes", "sidebar_remote_control",
             "sidebar_file_management", "sidebar_screen_mirroring", "sidebar_screen_extension",
             "sidebar_ai_search", "sidebar_little_cloth", "sidebar_group_collapse", "sidebar_group_expand",
             "folder", "file", "file_entry", "clipboard_sync", "notify", "notifi_sync", "setting",
             "search", "phone_frame", "transfer_record", "screen", "screen_share", "disconnect"]:
    names[f"{name}.svg"] = source / "svg" / f"{name}.svg"
copied = []
for name, path in names.items():
    if path.is_file():
        shutil.copyfile(path, target / name)
        copied.append(name)
    else:
        print(f"Optional asset not found: {path.name}")
if not (target / "devices.png").is_file():
    raise SystemExit("缺少官方解包资源，请先运行 tools/inspect_package.py prepare。")
print(f"Prepared {len(copied)} official assets in {target}; assets remain excluded from Git.")
