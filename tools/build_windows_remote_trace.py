#!/usr/bin/env python3
"""Package the reviewed Windows trace scripts; no official files or credentials."""
from pathlib import Path
import argparse
import ipaddress
import json
from urllib.parse import urlparse
import zipfile

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--return-url", default="", help="可选：回传到本机虚拟机网段的 HTTP 地址")
parser.add_argument("--duration", type=int, default=180)
args = parser.parse_args()
if not 15 <= args.duration <= 300:
    parser.error("duration must be between 15 and 300 seconds")
if args.return_url:
    url = urlparse(args.return_url)
    try:
        address = ipaddress.IPv4Address(url.hostname or "")
        valid = address.is_private and not address.is_unspecified and url.port is not None
    except ValueError:
        valid = False
    if (not valid or url.scheme != "http" or url.username or url.password
            or url.path != "/upload" or url.query or url.fragment):
        parser.error("return-url must be the local VM bridge upload endpoint")
destination = root / "dist/windows-remote-trace.zip"
destination.parent.mkdir(parents=True, exist_ok=True)
names = ["trace_windows_remote.py", "windows_remote_agent.js",
         "start_windows_remote_trace.ps1", "start_windows_remote_trace.cmd"]
with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
    archive.writestr("recording-config.json", json.dumps({"return_url": args.return_url, "duration": args.duration}))
    for name in names:
        if name.endswith((".ps1", ".py")):
            # Deliver Chinese Windows scripts in the user's ANSI codepage.
            source = (root / "tools" / name).read_text(encoding="utf-8")
            if name.endswith(".py"):
                first, rest = source.split("\n", 1)
                source = first + "\n# -*- coding: gbk -*-\n" + rest
            archive.writestr(name, source.encode("gbk"))
        else:
            archive.write(root / "tools" / name, name)
    archive.writestr("使用说明.txt", (
                     "仅用于官方 OPPO 互联 17.100.15 / SDK 3.0.0.33205 的本地逆向测试。\n"
                     "1. 将压缩包解压到 Windows 虚拟机，打开官方 OPPO 互联。\n"
                     "2. 以管理员身份运行 start_windows_remote_trace.cmd（需要 Python 3）。\n"
                     "3. 等终端提示已附加/已核对模块；先在官方电脑端关闭再打开允许远控，以记录 SDK 登录，再用手机连接。\n"
                     "4. 等画面出现后点击、拖动、滚动，输入中文和 Ctrl+C；然后正常断开。\n"
                     "5. 三分钟后查看终端统计，保留新生成的 remote-trace-* 目录和同名 ZIP。\n"
                     "脚本核对 slsdk、P2P、桌面与 ORTC 四个 DLL 的哈希后才安装对应记录钩子。\n"
                     "新版增加 SDK 服务描述形状和二十字节接收帧，也会记录桌面业务、DataChannel 和加解密边界。\n"
                     "配置了本机回传地址时，结果 ZIP 会自动发送到这台 Linux 宿主机的项目目录。\n"
                     "媒体样本达到预算后会停止记录该进程的媒体，继续记录后续键鼠和控制消息到设定时间结束。\n"
                     "仅有 session_send_data 的锁屏 JSON 回包不能确认画面或键鼠数据已经取得。\n"
                     "若 summary.json 的 errors 非空，请同时保留 agent-errors.json。\n"
                     "remote-buffers.bin 含原始协议数据，留在本地，不公开上传。\n").encode("gbk"))
print(destination)
