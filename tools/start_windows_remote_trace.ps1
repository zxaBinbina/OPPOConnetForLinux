$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
py -3 -m pip install "frida>=17,<18" --disable-pip-version-check
if ($LASTEXITCODE -ne 0) { throw "Frida 安装失败" }
Write-Host "先打开官方 OPPO 互联，等待记录器准备完成。"
$duration = 180
$returnUrl = ""
if (Test-Path .\recording-config.json) {
    $config = Get-Content .\recording-config.json -Raw | ConvertFrom-Json
    $duration = [int]$config.duration
    $returnUrl = [string]$config.return_url
}
$before = @(Get-ChildItem -Directory -Filter "remote-trace-*" | ForEach-Object { $_.FullName })
Write-Host "请等待已附加/已核对提示，然后在官方电脑端关闭再打开允许远控，再用手机连接。"
Write-Host "出现画面后点击、拖动、滚动、输入中文和 Ctrl+C，最后正常断开；设定记录时间为 $duration 秒。"
py -3 .\trace_windows_remote.py --duration $duration
$record = Get-ChildItem -Directory -Filter "remote-trace-*" | Where-Object { $_.FullName -notin $before } |
    Sort-Object CreationTime -Descending | Select-Object -First 1
if ($null -ne $record) {
    $resultZip = $record.FullName + ".zip"
    Compress-Archive -Path ($record.FullName + "\*") -DestinationPath $resultZip -Force
    Write-Host "记录压缩包：$resultZip"
    if ($returnUrl) {
        try {
            Invoke-WebRequest -UseBasicParsing -Uri $returnUrl -Method Post -InFile $resultZip -ContentType "application/zip" | Out-Null
            Write-Host "结果已自动回传到 Linux 宿主机项目目录。"
        } catch {
            Write-Host "自动回传失败，结果 ZIP 已保留在当前目录。"
        }
    }
}
Read-Host "记录已结束，按 Enter 关闭窗口"
