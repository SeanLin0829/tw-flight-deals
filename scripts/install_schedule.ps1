<#
.SYNOPSIS
    建立 Windows 工作排程器任務，搭配 BIOS 定時開機（例：10:00）於每天 10:05 背景自動掃描、同步雲端看板，
    並在確認無人登入使用電腦時自動安全關機。
.DESCRIPTION
    - 預設以「不論使用者登入與否均執行（儲存 Windows 密碼）」＋「最高權限」註冊：
      1) BIOS 10:00 自動開機停在登入畫面時，10:05 仍會準時在背景啟動。
      2) 可正常讀取您帳號下 Windows 認證管理員儲存的 gh CLI 登入權杖，完成 db-snapshot 與 GitHub Pages 同步。
      3) 跑完時若偵測您已經登入使用電腦，絕對不會關機；若無人登入，則倒數 60 秒自動關機。
.EXAMPLE
    # 推薦（請以「系統管理員身分」開啟 PowerShell 執行）：建立每天 10:05 無人背景排程＋跑完自動關機
    powershell -ExecutionPolicy Bypass -File .\scripts\install_schedule.ps1

    # 自訂多個時段（例如每天 10:05 與 22:05）
    powershell -ExecutionPolicy Bypass -File .\scripts\install_schedule.ps1 -RunTimes "10:05","22:05"

    # 若不希望自動關機，只做背景掃描與同步
    powershell -ExecutionPolicy Bypass -File .\scripts\install_schedule.ps1 -NoAutoShutdown
#>
param(
    [string]$TaskName = "TWFlightDealsMonitor",
    [string[]]$RunTimes = @("10:05"),
    [switch]$NoAutoShutdown,
    [int]$ShutdownDelaySeconds = 60,
    [switch]$InteractiveOnly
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

# 檢查系統管理員權限（註冊「不論使用者登入與否均執行」＋「最高權限」需要系統管理員）
$IsAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $InteractiveOnly -and -not $IsAdmin) {
    Write-Host "⚠️ 註冊「沒登入桌面也能背景自動執行＋自動關機」的排程需要系統管理員權限！" -ForegroundColor Yellow
    Write-Host "請在 Windows 搜尋「PowerShell」→ 右鍵「以系統管理員身分執行」，再貼上以下指令：" -ForegroundColor Cyan
    Write-Host ""
    Write-Host "  powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`"" -ForegroundColor White
    Write-Host ""
    exit 1
}

$PsArgs = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$SyncScript`""
if (-not $NoAutoShutdown) {
    $PsArgs += " -ShutdownIfUnattended -ShutdownDelaySeconds $ShutdownDelaySeconds"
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
$Description = "台北（松山／桃園）直飛日韓機票監控：每日自動掃描、同步 db-snapshot 與 GitHub Pages，無人登入時自動安全關機。"

if ($InteractiveOnly) {
    $Principal = New-ScheduledTaskPrincipal -UserId $CurrentUser -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $Action `
        -Trigger $Triggers `
        -Settings $Settings `
        -Principal $Principal `
        -Description $Description `
        -Force | Out-Null
} else {
    Write-Host "=== 設定「不論使用者登入與否均執行」背景憑證 ===" -ForegroundColor Cyan
    Write-Host "請輸入目前 Windows 帳號（$CurrentUser）的登入密碼，讓系統於 BIOS 自動開機停在登入畫面時，" -ForegroundColor Gray
    Write-Host "仍可在背景準時掃描並讀取 gh CLI 憑證同步至 GitHub Pages：" -ForegroundColor Gray
    $Cred = Get-Credential -UserName $CurrentUser -Message "輸入 $CurrentUser 的 Windows 登入密碼以註冊無人值守背景排程"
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
}

Write-Host "`n✅ 已成功建立 Windows 工作排程任務：$TaskName" -ForegroundColor Green
Write-Host "排程時間   ：每天 $($RunTimes -join '、')"
Write-Host "執行模式   ：$(if ($InteractiveOnly) { '僅登入時執行' } else { '不論是否登入皆背景執行（支援 BIOS 定時開機）' })"
Write-Host "無人關機   ：$(if ($NoAutoShutdown) { '關閉' } else { "開啟（確認無人登入桌面時，完成後倒數 $ShutdownDelaySeconds 秒安全關機）" })"
Write-Host "執行紀錄   ：$ProjectRoot\logs\sync_schedule.log"
Write-Host "`n提醒：若您使用 Microsoft 帳號登入 Windows 並習慣用 PIN，上方密碼請填「Microsoft 帳號原密碼」（而非 PIN）。" -ForegroundColor DarkGray
Write-Host "建議首次安裝後，在「工作排程器」右鍵該任務執行一次驗證流程（因您正在使用電腦，不會觸發關機）。" -ForegroundColor Yellow
