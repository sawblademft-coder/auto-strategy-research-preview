@echo off
chcp 65001 >nul
echo ======================================================
echo   自動操盤戰略研究 — 啟動本機 Python 回測伺服器
echo ======================================================
cd /d "%~dp0backend"
start "" http://127.0.0.1:8012/
"c:\Users\USER\Desktop\Antigravity\tw-backtest-platform\backend\.venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8012
pause
