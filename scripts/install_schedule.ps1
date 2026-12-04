<#
.SYNOPSIS
    建立 Windows 工作排程器任務，每天早晚各自動執行一次台北飛日韓便宜機票監控。
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\install_schedule.ps1
    powershell -ExecutionPolicy Bypass -File .\scripts\install_schedule.ps1 -MorningTime "09:00" -EveningTime "21:00"
#>
param(
    [string]$TaskName = "TWFlightDealsMonitor",
    [string]$MorningTime = "08:30",
    [string]$EveningTime = "20:30"
)

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$MainPy = Join-Path $ProjectRoot "main.py"

if (-not (Test-Path $PythonExe)) {
    throw "找不到虛擬環境 Python：$PythonExe，請先建立 .venv 並安裝 requirements.txt。"
}

$Action = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument "`"$MainPy`"" `
    -WorkingDirectory $ProjectRoot

$TriggerMorning = New-ScheduledTaskTrigger -Daily -At $MorningTime
$TriggerEvening = New-ScheduledTaskTrigger -Daily -At $EveningTime

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger @($TriggerMorning, $TriggerEvening) `
    -Settings $Settings `
    -Description "台北（松山／桃園）飛日韓便宜機票監控工具，每日早晚自動查詢並寄送 Gmail 特價通知。" `
    -Force | Out-Null

Write-Host "已成功建立 Windows 排程任務：$TaskName" -ForegroundColor Green
Write-Host "排程時間：每天 $MorningTime 與 $EveningTime"
Write-Host "執行路徑：$PythonExe `"$MainPy`""
Write-Host "提示：您可在 Windows「工作排程器」中隨時手動測試或調整時段。"
