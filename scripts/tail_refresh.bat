@echo off
rem tail_refresh.bat - post-close data verification & repair (21:45 scheduled).
rem Runs: repair_day (fill missing kline/ETF) -> etf_flow_sync (ETF snapshot & fund flow) -> coverage check.
rem Exit code 1 => coverage still insufficient (watchdog should alert).
rem NOTE: python's own log goes to data\logs\tail_refresh.log; this bat redirects stdout/stderr to a
rem SEPARATE file (tail_refresh_console.log). Redirecting to the same file creates a sharing violation
rem (cmd opens the redirect handle without write sharing) -> python PermissionError when it appends.
chcp 65001 >nul
set ROOT=%~dp0..
cd /d "%ROOT%"
set "PY=%ROOT%\.update-venv\Scripts\python.exe"
set "LOG=%ROOT%\data\logs\tail_refresh_console.log"
if not exist "%ROOT%\data\logs" mkdir "%ROOT%\data\logs"
>>"%LOG%" echo [%DATE% %TIME%] tail_refresh.bat start
"%PY%" -u "%ROOT%\scripts\tail_refresh.py" >> "%LOG%" 2>&1
set "RC=%ERRORLEVEL%"
>>"%LOG%" echo [%DATE% %TIME%] tail_refresh.bat exit=%RC%
exit /b %RC%
