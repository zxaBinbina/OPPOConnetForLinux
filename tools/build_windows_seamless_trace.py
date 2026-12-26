#!/usr/bin/env python3
"""Build the local passive LAN diagnostics package using Windows ANSI/GBK."""
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[1]
NAMES = ["trace_windows_seamless.py", "windows_seamless_agent.js",
         "start_windows_seamless_trace.ps1", "start_windows_seamless_trace.cmd"]
INSTRUCTIONS = """用于官方 OPPO 互联 Windows 17.100.15 的同账号自动连接诊断。
1. 将本包解压到 Windows 虚拟机。确认电脑和手机登录同一 OPPO / 欢太账号，并连接同一 Wi-Fi。
   虚拟机需直接与手机所在局域网互通（例如有线桥接）；默认 NAT 网络可能无法发现手机。
2. 打开官方 OPPO 互联，以管理员身份运行 start_windows_seamless_trace.cmd（需要 Python 3）。
3. 保持已有连接，等终端显示“已核对官方客户端”后，将手机 Wi-Fi 关闭约五秒再打开，重新加入原 Wi-Fi。
4. 等待手机自动重连，记录是否出现确认框。不要点击手动“断开连接”，它可能触发当天不再自动连接的限制；不需要进入“远程控制电脑”。
5. 三分钟后保留新生成的 seamless-trace-* 目录，将其复制回 Linux 项目 work/windows-seamless-runtime/，供本地分析。
脚本只附加本机 devicespace.exe，并在核对官方文件 SHA-256 后被动记录 10150 / 10151 / 10152 / 10153 / 10155 / 10502 端口。
不读取账号文件、令牌或私钥，不调用云账号接口，不主动创建连接或改变手机认证流程。
异步接收按 WinSock / IOCP 完成时的实际长度保存；旧连接在录制前的握手无法补录，因此开始录制后通过短暂 Wi-Fi 中断触发新连接。
summary.json 只含安全计数与错误码。若有 agent_error，请同时保留 agent-errors.json。
seamless-buffers.bin 是原始局域网协议数据，请留在本地。
"""


def build(destination=None):
    destination = Path(destination) if destination else ROOT / "dist/windows-seamless-trace.zip"
    destination.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in NAMES:
            source = (ROOT / "tools" / name).read_text(encoding="utf-8")
            if name.endswith(".py"):
                first, rest = source.split("\n", 1)
                source = first + "\n# -*- coding: gbk -*-\n" + rest
                raw = source.encode("gbk")
                compile(raw, name, "exec")
            elif name.endswith(".ps1"):
                raw = source.encode("gbk")
            else:
                raw = source.encode("utf-8")
            archive.writestr(name, raw)
        archive.writestr("LICENSE", (ROOT / "LICENSE").read_bytes())
        archive.writestr("使用说明.txt", INSTRUCTIONS.encode("gbk"))
    return destination


if __name__ == "__main__":
    print(build())
