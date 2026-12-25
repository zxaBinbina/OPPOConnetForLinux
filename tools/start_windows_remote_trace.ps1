$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
py -3 -m pip install "frida>=17,<18" --disable-pip-version-check
if ($LASTEXITCODE -ne 0) { throw "Frida 安装失败" }
Write-Host "先打开官方 OPPO 互联，再在手机上远控 Windows 电脑。记录将在两分钟后结束。"
py -3 .\trace_windows_remote.py --duration 120
Read-Host "记录已结束，按 Enter 关闭窗口"
