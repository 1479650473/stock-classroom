@echo off
rem Weekly database health check (registered as StockClassroom-DBWeekly).
rem Keep this file ASCII-only: Chinese literals in .bat break on this host.
chcp 65001 >nul
set ROOT=%~dp0..\..
cd /d "%ROOT%"
if not exist "data\logs" mkdir "data\logs"
".update-venv\Scripts\python.exe" "scripts\db_maintenance\weekly_health.py" >> "data\logs\db_weekly.log" 2>&1
rem Also refresh the human-readable DB overview report (data types / coverage / freshness)
".update-venv\Scripts\python.exe" "scripts\db_maintenance\db_report.py" >> "data\logs\db_weekly.log" 2>&1
exit /b %ERRORLEVEL%
