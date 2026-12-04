<#
.SYNOPSIS
    移除台北飛日韓便宜機票監控的 Windows 工作排程器任務。
#>
param(
    [string]$TaskName = "TWFlightDealsMonitor"
)

$ErrorActionPreference = "Stop"

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "已移除 Windows 排程任務：$TaskName" -ForegroundColor Yellow
} else {
    Write-Host "找不到排程任務：$TaskName（無需移除）" -ForegroundColor Cyan
}
