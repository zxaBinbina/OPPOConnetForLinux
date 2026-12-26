#!/usr/bin/env python3
"""Build the passive NDSF shape recorder for the pinned Windows service."""
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[1]
NAMES = ["trace_windows_seamless.py", "trace_windows_trustring.py", "windows_trustring_agent.js",
         "start_windows_trustring_trace.ps1", "start_windows_trustring_trace.cmd"]
INSTRUCTIONS = """官方 Windows 17.100.15 TrustRing 登记格式对照。
1. 等本机内存充足后再启动 Windows 11 虚拟机；保持原 NAT 网卡，不需要接网线或更改网络设置。
2. 解压本包，打开官方 OPPO 互联，以管理员身份运行 start_windows_trustring_trace.cmd。
3. 看到“已核对官方客户端”后，在账号页登录同一账号；若已经登录，可退出后再登录一次。
4. 等待三分钟，保留生成的 trustring-trace-* 目录，供本地对照分析。
仅在核对原 devicespace.exe SHA-256 后观察原版调用。
只保存字段名称、类型、长度、编码特征及返回码，不保存令牌、私钥、公钥或签名的实际值。
记录器不读取账号文件、不主动请求云接口、不修改官方客户端或数据库。
若只收到 hook_installed，表示本次没有捕获登录/登记阶段，不能据此判断登记成功。
"""


def build(destination=None):
    destination = Path(destination) if destination else ROOT / "dist/windows-trustring-trace.zip"
    destination.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in NAMES:
            source = (ROOT / "tools" / name).read_text(encoding="utf-8")
            if name.endswith(".py"):
                first, rest = source.split("\n", 1)
                source = first + "\n# -*- coding: gbk -*-\n" + rest
                raw = source.encode("gbk")
                compile(raw, name, "exec")
            else:
                raw = source.encode("gbk" if name.endswith(".ps1") else "utf-8")
            archive.writestr(name, raw)
        archive.writestr("LICENSE", (ROOT / "LICENSE").read_bytes())
        archive.writestr("使用说明.txt", INSTRUCTIONS.encode("gbk"))
    return destination


if __name__ == "__main__":
    print(build())
