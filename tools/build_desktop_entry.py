#!/usr/bin/env python3
"""Generate a KDE/Linux desktop entry for the local compatibility build."""
from pathlib import Path

root = Path(__file__).resolve().parents[1]
destination = root / 'dist/oppo-connect-linux.desktop'
destination.parent.mkdir(exist_ok=True)
launcher = str(root / 'scripts/run-client.sh').replace('\\', '\\\\').replace('"', '\\"')
icon = root / 'work/gui-runtime/resources/icon.png'
destination.write_text(f'''[Desktop Entry]
Type=Application
Name=OPPO Connect for Linux (Experimental)
Name[zh_CN]=OPPO 互联（Linux 实验版）
Comment=Experimental Linux compatibility build of O+ Connect
Comment[zh_CN]=O+ Connect 的 Linux 兼容实验构建
Exec="{launcher}"
Icon={icon}
Terminal=false
StartupNotify=true
Categories=Network;FileTransfer;
''')
destination.chmod(0o755)
print(destination)
