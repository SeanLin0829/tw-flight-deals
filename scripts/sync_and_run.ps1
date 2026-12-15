<#
.SYNOPSIS
    本機一鍵執行台北飛日韓泰越機票掃描，自動同步資料庫至 GitHub Release 與更新 GitHub Pages 線上看板，
    並支援無人值守（BIOS 定時開機免密碼自動進桌面後，若連續閒置未操作）時自動安全關機。
.DESCRIPTION
    流程：
      1. 檢查 GitHub CLI (gh) 登入狀態，同步最新程式碼與 db-snapshot 雲端資料庫。
      2. 自動注入 REPORT_WEB_URL 後於本機執行全量掃描（含報表產出與 Email 快報）。
      3. 上傳最新 data/flight_prices.db 至 Release (db-snapshot)。
      4. 若本次有更新 reports/latest.html（通過覆蓋率門檻），上傳 latest.html 並觸發 publish-pages.yml
         於約 15~25 秒內完成 GitHub Pages 線上看板部署（零 Git commit 膨脹）。
      5. 若指定 -ShutdownIfUnattended，結束前進行智慧無人偵測：
         - 偵測鍵盤／滑鼠閒置時間（GetLastInputInfo）：若閒置未滿 IdleMinutes（預設 10 分鐘），
           代表您正在使用電腦 → 完全不打擾、直接結束不關機。
         - 若連續閒置已達 IdleMinutes（例如 BIOS 10:00 自動開機無人操作）：
           跳出 60 秒置頂倒數提示視窗（您若剛好在看影片，點「取消」或動一下滑鼠鍵盤即可中止）；
           若 60 秒內無人取消且持續閒置，即安全關機。
.EXAMPLE
    # 標準全流程（手動執行，跑完不關機）
    powershell -ExecutionPolicy Bypass -File .\scripts\sync_and_run.ps1

    # 排程無人值守模式（BIOS 10:00 開機 -> 10:05 跑完 -> 若超過 10 分鐘沒動鍵鼠就倒數 60 秒關機）
    powershell -ExecutionPolicy Bypass -File .\scripts\sync_and_run.ps1 -ShutdownIfUnattended

    # 安全測試無人偵測邏輯（不重掃、不真的關機）
    powershell -ExecutionPolicy Bypass -File .\scripts\sync_and_run.ps1 -PublishOnly -ShutdownIfUnattended -DryRunShutdown
#>
param(
    [switch]$PublishOnly,
    [switch]$UploadDb,
    [switch]$NoEmail,
    [switch]$OpenReport,
    [switch]$SkipDbSync,
    [switch]$NoWaitPages,
    [switch]$ShutdownIfUnattended,
    [int]$IdleMinutes = 10,
    [int]$ShutdownDelaySeconds = 60,
    [switch]$DryRunShutdown,
    [string[]]$Cities = @()
)

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectRoot

$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$DbPath = Join-Path $ProjectRoot "data\flight_prices.db"
$LatestHtml = Join-Path $ProjectRoot "reports\latest.html"
$LatestJson = Join-Path $ProjectRoot "reports\latest.json"
$LogsDir = Join-Path $ProjectRoot "logs"
$TranscriptPath = Join-Path $LogsDir "sync_schedule.log"

New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null

# 若排程紀錄檔超過 2MB 自動保留一份 .bak 並輪替
if ((Test-Path $TranscriptPath) -and ((Get-Item $TranscriptPath).Length -gt 2MB)) {
    Move-Item -Path $TranscriptPath -Destination "$TranscriptPath.bak" -Force -ErrorAction SilentlyContinue
}

$TranscriptStarted = $false
try {
    Start-Transcript -Path $TranscriptPath -Append | Out-Null
    $TranscriptStarted = $true
} catch {
    Write-Warning "無法啟動 Transcript 紀錄：$($_.Exception.Message)"
}

function Get-UserIdleSeconds {
    <#
    .SYNOPSIS
        透過 Win32 GetLastInputInfo 取得目前互動桌面距離上次鍵盤／滑鼠操作之閒置秒數。
        若查詢失敗則保守回傳 0（視為有人使用中，絕不誤關機）。
    #>
    try {
        if (-not ("TWFlightUserInputHelper" -as [type])) {
            Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class TWFlightUserInputHelper {
    [StructLayout(LayoutKind.Sequential)]
    struct LASTINPUTINFO {
        public uint cbSize;
        public uint dwTime;
    }
    [DllImport("user32.dll")]
    static extern bool GetLastInputInfo(ref LASTINPUTINFO plii);
    public static double GetIdleSeconds() {
        LASTINPUTINFO lii = new LASTINPUTINFO();
        lii.cbSize = (uint)Marshal.SizeOf(typeof(LASTINPUTINFO));
        if (!GetLastInputInfo(ref lii)) return 0.0;
        uint tick = unchecked((uint)Environment.TickCount);
        uint diff = unchecked(tick - lii.dwTime);
        return diff / 1000.0;
    }
}
'@
        }
        return [TWFlightUserInputHelper]::GetIdleSeconds()
    } catch {
        Write-Warning "[閒置偵測] 無法讀取鍵鼠閒置時間（$($_.Exception.Message)），保守視為有人使用中。"
        return 0.0
    }
}

function Invoke-UnattendedShutdownIfSafe {
    param(
        [int]$MinIdleMinutes = 10,
        [int]$DelaySeconds = 60,
        [switch]$DryRun
    )
    Write-Host "`n=== [關機守衛] 檢查是否符合無人值守自動關機條件 ===" -ForegroundColor Cyan

    $safeIdleSec = [Math]::Max(60, $MinIdleMinutes * 60)
    $safeDelay = [Math]::Max(15, $DelaySeconds)

    # 1) 若系統根本無桌面程序（例如停在鎖定登入畫面），直接走倒數關機
    $explorers = @(Get-Process -Name "explorer" -ErrorAction SilentlyContinue)
    if ($explorers.Count -eq 0) {
        Write-Host "[關機守衛] 無桌面程序（停在登入畫面）-> 判定無人值守。" -ForegroundColor Cyan
        if ($DryRun) {
            Write-Host "[DryRunShutdown] 模擬觸發安全關機：shutdown.exe /s /t $safeDelay" -ForegroundColor Magenta
            return
        }
        & shutdown.exe /s /t $safeDelay /c "機票監控掃描與同步已完成，系統將於 $safeDelay 秒後自動關機。"
        return
    }

    # 2) 免密碼自動登入桌面情境：檢查鍵盤／滑鼠連續閒置秒數
    $idleSec = Get-UserIdleSeconds
    $idleMin = [Math]::Round($idleSec / 60.0, 1)
    Write-Host "[關機守衛] 偵測到目前鍵鼠閒置時間：$idleMin 分鐘（門檻：$MinIdleMinutes 分鐘）。" -ForegroundColor Cyan

    if ($idleSec -lt $safeIdleSec) {
        Write-Host "偵測到您近期有操作電腦（閒置 $idleMin 分鐘 < $MinIdleMinutes 分鐘），取消自動關機！" -ForegroundColor Green
        return
    }

    if ($DryRun) {
        Write-Host "[DryRunShutdown] 閒置已達門檻（$idleMin 分鐘），將彈出 $safeDelay 秒倒數提示視窗並於無人取消時關機。" -ForegroundColor Magenta
        return
    }

    # 3) 最後一道防呆：跳出置頂倒數提示視窗（防止您剛好看影片沒動滑鼠被誤關）
    Write-Host "鍵鼠已連續閒置 $idleMin 分鐘，顯示 $safeDelay 秒置頂倒數確認視窗（按「取消」或移動滑鼠即可中止）..." -ForegroundColor Yellow
    $cancelled = $false
    try {
        $wshell = New-Object -ComObject WScript.Shell
        $prompt = "台北飛日韓泰越機票監控已完成掃描與雲端同步！`n`n偵測到您已超過 $MinIdleMinutes 分鐘未操作電腦，系統將於 $safeDelay 秒後自動關機。`n`n若您正在使用或看影片，請點選「取消」即可中止關機。"
        # 1 = OK/Cancel, 48 = Exclamation icon, 4096 = SystemModal (最上層顯示)
        $resp = $wshell.Popup($prompt, $safeDelay, "機票監控自動關機倒數", 1 + 48 + 4096)
        # 回傳值：2 = 按下「取消」、-1 = 倒數逾時無人回應、1 = 按下「確定」
        if ($resp -eq 2) {
            $cancelled = $true
            Write-Host "使用者點選了「取消」，已中止自動關機。" -ForegroundColor Green
        }
    } catch {
        Write-Warning "無法顯示倒數視窗（$($_.Exception.Message)），改採 shutdown /t $safeDelay。"
    }

    if ($cancelled) {
        return
    }

    # 二次複查：若倒數期間您動過滑鼠或鍵盤，立刻中止關機！
    $idleAfter = Get-UserIdleSeconds
    if ($idleAfter -lt $safeIdleSec) {
        Write-Host "倒數期間偵測到鍵盤／滑鼠活動（閒置重設為 $([Math]::Round($idleAfter, 0)) 秒），已自動取消關機！" -ForegroundColor Green
        return
    }

    Write-Host "確認無人使用電腦，立即執行安全關機..." -ForegroundColor Yellow
    & shutdown.exe /s /t 10 /c "機票監控無人值守掃描已完成，將於 10 秒後關機（執行 shutdown /a 可取消）。"
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "shutdown.exe 回傳非零代碼：$LASTEXITCODE。"
    }
}

function Resolve-GhExe {
    $cmd = Get-Command gh -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $fallback = "C:\Program Files\GitHub CLI\gh.exe"
    if (Test-Path $fallback) { return $fallback }
    throw "找不到 GitHub CLI (gh)。請先安裝 GitHub CLI 並執行 gh auth login。"
}

$ExitCode = 0

try {
    $GhExe = Resolve-GhExe

    Write-Host "=== [1/4] 檢查 GitHub CLI 狀態與線上看板網址 ===" -ForegroundColor Cyan
    & $GhExe auth status | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "GitHub CLI 尚未登入，請先執行：& `"$GhExe`" auth login"
    }

    $PagesUrl = (& $GhExe api "repos/{owner}/{repo}/pages" --jq ".html_url" 2>$null)
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($PagesUrl)) {
        $PagesUrl = "https://seanlin0829.github.io/tw-flight-deals/"
    }
    $PagesUrl = $PagesUrl.Trim()
    $env:REPORT_WEB_URL = $PagesUrl
    Write-Host "線上看板網址：$PagesUrl" -ForegroundColor DarkGray

    $HtmlUpdated = $false
    $ScanExit = 0

    if (-not $PublishOnly) {
        if (-not (Test-Path $PythonExe)) {
            throw "找不到虛擬環境 Python：$PythonExe，請先建立 .venv 並安裝 requirements.txt。"
        }

        Write-Host "`n=== [2/4] 拉取最新程式碼與雲端資料庫快照 (db-snapshot) ===" -ForegroundColor Cyan
        $currentBranch = (git rev-parse --abbrev-ref HEAD 2>$null)
        if ($currentBranch -and $currentBranch.Trim() -eq "main") {
            git fetch origin --quiet
            if ($LASTEXITCODE -eq 0) {
                $behind = (git rev-list --count "HEAD..origin/main" 2>$null)
                if ($behind -and [int]$behind -gt 0) {
                    Write-Host "偵測到遠端有 $behind 筆新提交，嘗試 fast-forward 更新..." -ForegroundColor Yellow
                    git pull --ff-only origin main
                    if ($LASTEXITCODE -ne 0) {
                        Write-Warning "git pull --ff-only 未執行（本機可能有未提交修改），將維持目前本機程式碼繼續。"
                    }
                }
            }
        }

        if (-not $SkipDbSync) {
            New-Item -ItemType Directory -Force -Path (Join-Path $ProjectRoot "data") | Out-Null
            & $GhExe release download db-snapshot -p "flight_prices.db" -D "data" --clobber
            if ($LASTEXITCODE -ne 0) {
                Write-Warning "無法下載 db-snapshot 的 flight_prices.db，將沿用本機既有資料庫。"
            } else {
                Write-Host "已同步最新雲端資料庫：data\flight_prices.db" -ForegroundColor Green
            }
        }

        $BeforeMtime = if (Test-Path $LatestHtml) { (Get-Item $LatestHtml).LastWriteTimeUtc } else { [datetime]::MinValue }

        Write-Host "`n=== [3/4] 開始本機全量掃描（台灣住宅 IP） ===" -ForegroundColor Cyan
        $env:PYTHONIOENCODING = "utf-8"
        $env:PYTHONUNBUFFERED = "1"

        $PyArgs = @("main.py")
        if ($NoEmail) { $PyArgs += "--no-email" }
        if ($OpenReport -and (-not $ShutdownIfUnattended)) { $PyArgs += "--open-report" }
        if ($Cities.Count -gt 0) {
            $PyArgs += "--cities"
            $PyArgs += $Cities
        }

        & $PythonExe @PyArgs
        $ScanExit = $LASTEXITCODE
        if ($ScanExit -ne 0) {
            Write-Warning "本機掃描結束代碼為 $ScanExit（可能為全面失敗或異常），將跳過覆蓋雲端資料庫。"
        }

        $AfterMtime = if (Test-Path $LatestHtml) { (Get-Item $LatestHtml).LastWriteTimeUtc } else { [datetime]::MinValue }
        $HtmlUpdated = ($AfterMtime -gt $BeforeMtime)
    } else {
        Write-Host "`n=== [2/4 & 3/4] PublishOnly 模式：跳過掃描，直接發佈目前本機最新檔案 ===" -ForegroundColor Yellow
        if (-not (Test-Path $LatestHtml)) {
            throw "找不到 $LatestHtml，無法發佈線上看板。"
        }
        $HtmlUpdated = $true
    }

    Write-Host "`n=== [4/4] 同步至 GitHub Release 並更新 GitHub Pages 線上看板 ===" -ForegroundColor Cyan

    # 確保 db-snapshot Release 存在
    & $GhExe release view db-snapshot | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "找不到 GitHub Release 'db-snapshot'，請先確認儲存庫 Release 設定。"
    }

    $ShouldUploadDb = (-not $SkipDbSync) -and ($ScanExit -eq 0) -and ((-not $PublishOnly) -or $UploadDb) -and (Test-Path $DbPath)
    if ($ShouldUploadDb) {
        Write-Host "上傳最新資料庫 data\flight_prices.db -> Release db-snapshot..."
        & $GhExe release upload db-snapshot $DbPath --clobber
        if ($LASTEXITCODE -ne 0) {
            throw "上傳 flight_prices.db 至 db-snapshot 失敗！"
        }
        Write-Host "資料庫上傳完成。" -ForegroundColor Green
    } elseif ($PublishOnly -and -not $UploadDb) {
        Write-Host "PublishOnly 模式：保留雲端既有 flight_prices.db（若需一併上傳本機 DB 請加 -UploadDb）。" -ForegroundColor DarkGray
    }

    $ShouldPublishPages = $HtmlUpdated -and ($ScanExit -eq 0) -and ($Cities.Count -eq 0)
    if ($ShouldPublishPages) {
        Write-Host "上傳最新互動報表 reports\latest.html -> Release db-snapshot..."
        & $GhExe release upload db-snapshot $LatestHtml --clobber
        if ($LASTEXITCODE -ne 0) {
            throw "上傳 latest.html 至 db-snapshot 失敗！"
        }

        if (Test-Path $LatestJson) {
            Write-Host "上傳最新 JSON 報表 reports\latest.json -> Release db-snapshot..."
            & $GhExe release upload db-snapshot $LatestJson --clobber
            if ($LASTEXITCODE -ne 0) {
                throw "上傳 latest.json 至 db-snapshot 失敗！"
            }
        } else {
            Write-Warning "找不到 $LatestJson，本次將略過上傳 latest.json。"
        }

        # 記錄觸發前的最新 run id，避免 watch 到舊的 run
        $PrevRunId = (& $GhExe run list --workflow "publish-pages.yml" --limit 1 --json databaseId --jq ".[0].databaseId" 2>$null)
        if (-not $PrevRunId) { $PrevRunId = "" }

        Write-Host "觸發 GitHub Actions 工作流：publish-pages.yml..."
        & $GhExe workflow run "publish-pages.yml"
        if ($LASTEXITCODE -ne 0) {
            throw "觸發 publish-pages.yml 失敗！請確認 .github/workflows/publish-pages.yml 已推送至 main 分支。"
        }

        if ($NoWaitPages) {
            Write-Host "已送出線上看板部署請求！約 20 秒後生效：$PagesUrl" -ForegroundColor Green
        } else {
            Write-Host "等待 GitHub Pages 部署完成（約 15~30 秒）..." -ForegroundColor DarkGray
            $NewRunId = ""
            for ($i = 0; $i -lt 15; $i++) {
                Start-Sleep -Seconds 2
                $CurRunId = (& $GhExe run list --workflow "publish-pages.yml" --limit 1 --json databaseId --jq ".[0].databaseId" 2>$null)
                if ($CurRunId -and $CurRunId.Trim() -ne $PrevRunId.Trim()) {
                    $NewRunId = $CurRunId.Trim()
                    break
                }
            }

            if ($NewRunId) {
                & $GhExe run watch $NewRunId --exit-status
                if ($LASTEXITCODE -ne 0) {
                    throw "GitHub Pages 部署工作流 (Run #$NewRunId) 失敗，請前往 Actions 查看日誌。"
                }
                Write-Host "`n線上看板已同步更新完成！$PagesUrl" -ForegroundColor Green
            } else {
                Write-Warning "已觸發 publish-pages.yml，但逾時未取得新 Run ID；請稍候約 30 秒重新整理：$PagesUrl"
            }
        }
    } else {
        if ($Cities.Count -gt 0) {
            Write-Host "本次僅掃描指定城市（$($Cities -join ', ')），跳過覆蓋全航線線上看板。" -ForegroundColor Yellow
        } else {
            Write-Warning "本次未更新 reports\latest.html（可能掃描失敗或觸發覆蓋率 <80% 保護），保留既有線上看板不覆蓋。"
        }
    }
} catch {
    Write-Error "執行過程發生錯誤：$($_.Exception.Message)"
    $ExitCode = 1
} finally {
    if ($ShutdownIfUnattended) {
        Invoke-UnattendedShutdownIfSafe -MinIdleMinutes $IdleMinutes -DelaySeconds $ShutdownDelaySeconds -DryRun:$DryRunShutdown
    }
    if ($TranscriptStarted) {
        try { Stop-Transcript | Out-Null } catch {}
    }
}

exit $ExitCode
