$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
py -3 -m pip install "frida>=17,<18" --disable-pip-version-check
if ($LASTEXITCODE -ne 0) { throw "Frida 安装失败" }
Write-Host "保持官方 OPPO 互联的已有连接，开始记录后关闭并重新打开手机 Wi-Fi，触发同账号自动重连。记录持续三分钟。"
py -3 .\trace_windows_seamless.py --duration 180
Read-Host "记录已结束，保留 seamless-trace-* 目录，按 Enter 关闭窗口"
