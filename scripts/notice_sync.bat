@echo off
rem Daily announcements sync into data/notices.db (registered as StockClassroom-NoticeSync).
rem Keep this file ASCII-only: Chinese literals in .bat break on this host.
chcp 65001 >nul
set ROOT=%~dp0..
cd /d "%ROOT%"
if not exist "data\logs" mkdir "data\logs"
".update-venv\Scripts\python.exe" "scripts\notice_sync.py" >> "data\logs\notices_sync_task.log" 2>&1
exit /b %ERRORLEVEL%
