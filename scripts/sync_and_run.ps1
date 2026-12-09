<#
.SYNOPSIS
    本機一鍵執行台北飛日韓機票掃描，並自動同步資料庫至 GitHub Release 與更新 GitHub Pages 線上看板。
.DESCRIPTION
    流程：
      1. 檢查 GitHub CLI (gh) 登入狀態，同步最新程式碼與 db-snapshot 雲端資料庫。
      2. 自動注入 REPORT_WEB_URL 後於本機執行全量掃描（含報表產出與 Email 快報）。
      3. 上傳最新 data/flight_prices.db 至 Release (db-snapshot)。
      4. 若本次有更新 reports/latest.html（通過覆蓋率門檻），上傳 latest.html 並觸發 publish-pages.yml
         於約 15~25 秒內完成 GitHub Pages 線上看板部署（零 Git commit 膨脹）。
.EXAMPLE
    # 標準全流程（拉最新 DB -> 本機全量掃描寄信 -> 上傳 DB -> 更新線上看板）
    powershell -ExecutionPolicy Bypass -File .\scripts\sync_and_run.ps1

    # 僅將目前本機最新的 reports/latest.html 直接同步到線上看板（不重掃、也不覆蓋雲端 DB）
    powershell -ExecutionPolicy Bypass -File .\scripts\sync_and_run.ps1 -PublishOnly

    # 本機全量掃描但不寄信，跑完自動開報表並更新線上看板
    powershell -ExecutionPolicy Bypass -File .\scripts\sync_and_run.ps1 -NoEmail -OpenReport
#>
param(
    [switch]$PublishOnly,
    [switch]$UploadDb,
    [switch]$NoEmail,
    [switch]$OpenReport,
    [switch]$SkipDbSync,
    [switch]$NoWaitPages,
    [string[]]$Cities = @()
)

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectRoot

$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$DbPath = Join-Path $ProjectRoot "data\flight_prices.db"
$LatestHtml = Join-Path $ProjectRoot "reports\latest.html"

function Resolve-GhExe {
    $cmd = Get-Command gh -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $fallback = "C:\Program Files\GitHub CLI\gh.exe"
    if (Test-Path $fallback) { return $fallback }
    throw "找不到 GitHub CLI (gh)。請先安裝 GitHub CLI 並執行 gh auth login。"
}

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

if (-not $PublishOnly) {
    if (-not (Test-Path $PythonExe)) {
        throw "找不到虛擬環境 Python：$PythonExe，請先建立 .venv 並安裝 requirements.txt。"
    }

    Write-Host "`n=== [2/4] 拉取最新程式碼與雲端資料庫快照 (db-snapshot) ===" -ForegroundColor Cyan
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
    if ($OpenReport) { $PyArgs += "--open-report" }
    if ($Cities.Count -gt 0) {
        $PyArgs += "--cities"
        $PyArgs += $Cities
    }

    & $PythonExe @PyArgs
    $ScanExit = $LASTEXITCODE
    if ($ScanExit -ne 0) {
        Write-Warning "本機掃描結束代碼為 $ScanExit（可能為部分降級或錯誤），將檢查資料庫與報表狀態。"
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

$ShouldUploadDb = (-not $SkipDbSync) -and ((-not $PublishOnly) -or $UploadDb) -and (Test-Path $DbPath)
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

$ShouldPublishPages = $HtmlUpdated -and ($Cities.Count -eq 0)
if (-not $ShouldPublishPages) {
    if ($Cities.Count -gt 0) {
        Write-Host "本次僅掃描指定城市（$($Cities -join ', ')），跳過覆蓋全航線線上看板。" -ForegroundColor Yellow
    } else {
        Write-Warning "本次未更新 reports\latest.html（可能觸發覆蓋率 <80% 保護機制），保留既有線上看板不覆蓋。"
    }
    exit 0
}

Write-Host "上傳最新互動報表 reports\latest.html -> Release db-snapshot..."
& $GhExe release upload db-snapshot $LatestHtml --clobber
if ($LASTEXITCODE -ne 0) {
    throw "上傳 latest.html 至 db-snapshot 失敗！"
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
    exit 0
}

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
