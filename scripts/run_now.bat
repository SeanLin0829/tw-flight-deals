@echo off
chcp 65001 >nul
cd /d "%~dp0.."
echo 正在執行台北飛日韓便宜機票掃描，完成後將自動開啟互動式 HTML 報表...
".venv\Scripts\python.exe" main.py --open-report
pause
