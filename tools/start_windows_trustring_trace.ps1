$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
py -3 -m pip install "frida>=17,<18" --disable-pip-version-check
if ($LASTEXITCODE -ne 0) { throw "Frida 安装失败" }
Write-Host "保持现有 NAT 网络，不用接网线。打开官方互联，核对成功后在账号页登录同一账号。"
py -3 .\trace_windows_trustring.py --duration 180
Read-Host "保留 trustring-trace-* 目录，按 Enter 关闭窗口"
