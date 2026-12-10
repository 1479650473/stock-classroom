@echo off
rem Weekly full rebuild of the three derived tables:
rem   st_history (from notices) -> limit_event (needs st_history) -> suspend_history
rem Order matters: suspend_history rebuilds trade_day too, and limit_event needs st_history.
rem Runs Friday evening before the DB health check.
rem Keep this file ASCII-only: Chinese literals in .bat break on this host.
chcp 65001 >nul
set ROOT=%~dp0..
cd /d "%ROOT%"
if not exist "data\logs" mkdir "data\logs"
echo ==== %DATE% %TIME% ==== >> "data\logs\derive_weekly.log"
".update-venv\Scripts\python.exe" "scripts\derive_st_history.py" --apply >> "data\logs\derive_weekly.log" 2>&1
".update-venv\Scripts\python.exe" "scripts\derive_limit_events.py" --start 2016 --end 2099 >> "data\logs\derive_weekly.log" 2>&1
".update-venv\Scripts\python.exe" "scripts\derive_suspend_history.py" --apply >> "data\logs\derive_weekly.log" 2>&1
set "RC=%ERRORLEVEL%"
rem Weekly FULL HiThink dump refresh (daily-k ~173 MB, ~2-4 min): repairs any drift /
rem missed days in kline_unadj, and refreshes the full adjustment-event table.
".update-venv\Scripts\python.exe" "scripts\hithink_sync.py" --mode full >> "data\logs\derive_weekly.log" 2>&1
if errorlevel 1 set "RC=1"
exit /b %RC%
