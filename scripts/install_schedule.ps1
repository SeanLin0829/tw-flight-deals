<#
.SYNOPSIS
    建立 Windows 工作排程器任務，搭配 BIOS 定時開機（免密碼自動進桌面，例：10:00）
    於每天 10:05 與 21:00 隱藏視窗背景執行掃描與雲端同步，並在確認連續閒置無人使用時自動安全關機。
.DESCRIPTION
    - 預設採用「Interactive（免密碼自動登入桌面適用）」模式：
      1) 無需輸入 Windows 密碼、無需系統管理員權限即可直接註冊完成。
      2) 直接使用您目前的登入工作階段，gh CLI 憑證與 Win32 鍵鼠閒置偵測（GetLastInputInfo）100% 正常運作。
      3) 跑完後若偵測到您過去 10 分鐘內有動過滑鼠／鍵盤，完全不打擾也不關機；
         若連續閒置超過 10 分鐘（BIOS 自動開機無人操作），則跳出 60 秒置頂倒數提示視窗，無人取消即安全關機。
.EXAMPLE
    # 推薦（免密碼、一般 PowerShell 直接執行即可）：每天 10:05 與 21:00 執行＋無人操作自動關機
    powershell -ExecutionPolicy Bypass -File .\scripts\install_schedule.ps1

    # 自訂時段或閒置門檻（例如每天 10:05 與 22:05，閒置 15 分鐘才關機）
    powershell -ExecutionPolicy Bypass -File .\scripts\install_schedule.ps1 -RunTimes "10:05","22:05" -IdleMinutes 15

    # 若不希望自動關機，只做背景掃描與同步
    powershell -ExecutionPolicy Bypass -File .\scripts\install_schedule.ps1 -NoAutoShutdown
#>
param(
    [string]$TaskName = "TWFlightDealsMonitor",
    [string[]]$RunTimes = @("10:05", "21:00"),
    [switch]$NoAutoShutdown,
    [int]$IdleMinutes = 10,
    [int]$ShutdownDelaySeconds = 60,
    [switch]$BackgroundWithPassword
)

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$SyncScript = Join-Path $ProjectRoot "scripts\sync_and_run.ps1"
$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $SyncScript)) {
    throw "找不到同步執行腳本：$SyncScript"
}
if (-not (Test-Path $PythonExe)) {
    throw "找不到虛擬環境 Python：$PythonExe，請先建立 .venv 並安裝 requirements.txt。"
}

$PsArgs = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$SyncScript`""
if (-not $NoAutoShutdown) {
    $PsArgs += " -ShutdownIfUnattended -IdleMinutes $IdleMinutes -ShutdownDelaySeconds $ShutdownDelaySeconds"
}

$Action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument $PsArgs `
    -WorkingDirectory $ProjectRoot

$Triggers = @()
foreach ($t in $RunTimes) {
    $Triggers += New-ScheduledTaskTrigger -Daily -At $t
}

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -WakeToRun `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1)

$CurrentUser = "$env:USERDOMAIN\$env:USERNAME"
$Description = "台北（松山／桃園）直飛日韓泰越機票監控：每日自動掃描、同步 db-snapshot 與 GitHub Pages，連續閒置無人操作時自動安全關機。"

if ($BackgroundWithPassword) {
    $IsAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator
    )
    if (-not $IsAdmin) {
        throw "使用 -BackgroundWithPassword 模式需要以系統管理員身分執行 PowerShell。"
    }
    $Cred = Get-Credential -UserName $CurrentUser -Message "輸入 $CurrentUser 的 Windows 登入密碼以註冊無登入背景排程"
    $PlainPassword = $Cred.GetNetworkCredential().Password
    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $Action `
        -Trigger $Triggers `
        -Settings $Settings `
        -User $Cred.UserName `
        -Password $PlainPassword `
        -RunLevel Highest `
        -Description $Description `
        -Force | Out-Null
} else {
    # 免密碼自動進桌面環境（Interactive 模式）：直接讀取 gh 憑證與精準鍵鼠閒置時間
    $Principal = New-ScheduledTaskPrincipal -UserId $CurrentUser -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $Action `
        -Trigger $Triggers `
        -Settings $Settings `
        -Principal $Principal `
        -Description $Description `
        -Force | Out-Null
}

Write-Host "`n✅ 已成功建立 Windows 工作排程任務：$TaskName" -ForegroundColor Green
Write-Host "排程時間   ：每天 $($RunTimes -join '、')"
Write-Host "執行模式   ：$(if ($BackgroundWithPassword) { '不論是否登入皆背景執行（已儲存密碼）' } else { '免密碼自動登入桌面隱藏背景執行（支援鍵鼠閒置偵測）' })"
Write-Host "無人關機   ：$(if ($NoAutoShutdown) { '關閉' } else { "開啟（鍵鼠連續閒置 >= $IdleMinutes 分鐘時，彈出 $ShutdownDelaySeconds 秒可取消倒數視窗後關機）" })"
Write-Host "執行紀錄   ：$ProjectRoot\logs\sync_schedule.log"
