#!/usr/bin/env bash
set -euo pipefail
project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
entry="$project_root/dist/oppo-connect-linux.desktop"
if [[ ! -f "$entry" ]]; then
    python3 "$project_root/tools/build_desktop_entry.py"
fi
applications_directory="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$applications_directory"
install -m 644 "$entry" "$applications_directory/oppo-connect-linux.desktop"
if command -v update-desktop-database >/dev/null; then
    update-desktop-database "$applications_directory"
fi
printf '已安装桌面入口：%s\n' "$applications_directory/oppo-connect-linux.desktop"
