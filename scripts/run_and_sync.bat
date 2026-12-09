@echo off
chcp 65001 >nul
cd /d "%~dp0.."
echo ====================================================================
echo  台北飛日韓便宜機票監控 - 本機全量掃描 ＋ 一鍵同步 GitHub Pages 看板
echo ====================================================================
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sync_and_run.ps1"
echo.
pause
