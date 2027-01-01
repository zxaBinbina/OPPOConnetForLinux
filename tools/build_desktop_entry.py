#!/usr/bin/env python3
"""Generate KDE application and Dolphin entries for the local native client."""
from pathlib import Path
import argparse
import sys

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "src"))
from app_metadata import APP_NAME, APP_NAME_EN
from desktop_integration import desktop_argument
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--compat', action='store_true', help='生成独立的 Wine 兼容实验入口')
args = parser.parse_args()
destination = root / ('dist/oppo-connect-wine.desktop' if args.compat else 'dist/oppo-connect-linux.desktop')
destination.parent.mkdir(exist_ok=True)
launcher_path = root / ('scripts/run-client.sh' if args.compat else 'scripts/run-native.sh')
launcher = desktop_argument(launcher_path)
icon = root / 'work/gui-runtime/resources/icon.png' if args.compat else root / 'ui/assets/logo.png'
name = f'{APP_NAME}（Wine 兼容实验）' if args.compat else APP_NAME
comment = 'O+ Connect 的 Wine 兼容实验构建' if args.compat else '连接手机、收发文件并同步剪贴板和通知'
destination.write_text(f'''[Desktop Entry]
Type=Application
Name={APP_NAME_EN}{' (Wine)' if args.compat else ''}
Name[zh_CN]={name}
Comment={'Wine compatibility experiment' if args.compat else 'Native Linux O+ Connect client'}
Comment[zh_CN]={comment}
Exec={launcher}
Icon={icon}
Terminal=false
StartupNotify=true
StartupWMClass=oppo-connect-linux
Categories=Network;FileTransfer;
''')
destination.chmod(0o755)
print(destination)
if not args.compat:
    menu = root / 'dist/oppo-connect-send.desktop'
    menu.write_text(f'''[Desktop Entry]
Type=Service
Name={APP_NAME_EN}
Name[zh_CN]={APP_NAME}
MimeType=application/octet-stream;inode/directory;
X-KDE-ServiceTypes=KonqPopupMenu/Plugin
X-KDE-Protocols=file
X-KDE-Priority=TopLevel
Actions=SendToPhone;

[Desktop Action SendToPhone]
Name=Send with {APP_NAME_EN}
Name[zh_CN]=通过{APP_NAME}发送到手机
Icon=smartphone
Exec={launcher} --send %F
''')
    menu.chmod(0o755)
    print(menu)
