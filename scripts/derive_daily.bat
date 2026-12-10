@echo off
rem Daily incremental refresh of limit_event (current year only). ~10s.
rem Keep this file ASCII-only: Chinese literals in .bat break on this host.
chcp 65001 >nul
set ROOT=%~dp0..
cd /d "%ROOT%"
if not exist "data\logs" mkdir "data\logs"
".update-venv\Scripts\python.exe" "scripts\derive_limit_events.py" --incremental >> "data\logs\derive_daily.log" 2>&1
set "RC=%ERRORLEVEL%"
rem HiThink Market Dumps sync: unadjusted daily K + adjustment events (1.3 MB, ~30s).
rem Why daily: without it kline_unadj falls behind (was 3 trading days behind on 2026-11-04)
rem and the self-maintained qfq / adj_event layer goes stale.
".update-venv\Scripts\python.exe" "scripts\hithink_sync.py" --mode auto >> "data\logs\derive_daily.log" 2>&1
set "HRC=%ERRORLEVEL%"
if not "%HRC%"=="0" (
  if not "%HRC%"=="1" if not "%HRC%"=="2" if not "%HRC%"=="4" set "HRC=2"
  if "%RC%"=="0" set "RC=%HRC%"
)
if "%HRC%"=="0" call :udc_a08_publish
rem Convertible bonds: list/elements + today's bar from spot + 4 bond indices (~15s).
rem Full history (~6 min, sina, serial) auto-triggers only when the gap exceeds 10 days
rem or new bonds appear -- see scripts/bond_sync.py.
".update-venv\Scripts\python.exe" "scripts\bond_sync.py" --mode auto >> "data\logs\bond_sync.log" 2>&1
if errorlevel 1 set "RC=1"
rem Secondary bond fund index (self-built, ~15s): one bulk NAV request covers all open funds,
rem then appends today's index point. History is built by `bond_fund_index.py --mode build`.
".update-venv\Scripts\python.exe" "scripts\bond_fund_index.py" --mode daily >> "data\logs\bond_fund_index.log" 2>&1
if errorlevel 1 set "RC=1"
rem Bond extras (~16s): treasury futures 4 contracts + current-year ChinaBond yield curves + REITs.
".update-venv\Scripts\python.exe" "scripts\bond_extra_sync.py" --mode daily >> "data\logs\bond_extra.log" 2>&1
if errorlevel 1 set "RC=1"
rem Futures (~42s): index futures IF/IH/IC/IM + 48 commodity main-continuous contracts.
".update-venv\Scripts\python.exe" "scripts\futures_sync.py" --mode daily >> "data\logs\futures_sync.log" 2>&1
if errorlevel 1 set "RC=1"
rem HK/US quotes (~11s): 5 HK + 5 US pilot list via Guosen official skills API (key outside repo).
".update-venv\Scripts\python.exe" "scripts\hk_us_sync.py" --mode daily >> "data\logs\hk_us.log" 2>&1
if errorlevel 1 set "RC=1"
rem THS client APIs (~8s): popularity / limit history / lhb list / concepts / index constituents.
rem WARNING: reverse-engineered undocumented endpoints, research use only (see docs/THS_CLIENT_API.md).
".update-venv\Scripts\python.exe" "scripts\ths_client_sync.py" --mode daily >> "data\logs\ths_client.log" 2>&1
if errorlevel 1 set "RC=1"
rem trade_day tail update (~0.2s): previously rebuilt only on Friday, so Mon-Thu the data
rem page showed last Friday as "latest trading day" and flagged current data as "future".
".update-venv\Scripts\python.exe" "scripts\update_trade_day.py" --mode tail >> "data\logs\derive_daily.log" 2>&1
if errorlevel 1 set "RC=1"
rem Daily K-line dual-source check against HiThink official dump (last 10 trading days).
rem NOTE: this exits 1 when it finds data differences -- a WARNING, not a task failure,
rem so its exit code must NOT become the task exit code (that caused false rc=1 before).
rem Results are written to data\logs\hithink_daily_check.log and output\db_maintenance\*.json.
".update-venv\Scripts\python.exe" "scripts\hithink_daily_check.py" >> "data\logs\derive_daily.log" 2>&1
exit /b %RC%

:udc_a08_publish
if not defined UDC_A08_ROOT set "UDC_A08_ROOT=D:\小光工作区\shared_quant_data\staging\universal_data_core_v01"
if not defined UDC_A08_PY set "UDC_A08_PY=D:\小光工作区\projects\shared-quant-data\.venv\Scripts\python.exe"
if not defined UDC_A08_SCRIPT set "UDC_A08_SCRIPT=D:\小光工作区\projects\shared-quant-data\scripts\ucore\publish_daily.py"
if not defined UDC_A08_LEASE set "UDC_A08_LEASE=%ROOT%\config\udc_a08_publish_lease.json"
if not exist "%UDC_A08_LEASE%" (
  echo [udc_a08] no publish lease ^(single-use window absent^) >> "data\logs\udc_a08_publish.log"
  exit /b 0
)
"%UDC_A08_PY%" "%UDC_A08_SCRIPT%" --root "%UDC_A08_ROOT%" --db "%ROOT%\data\kline.db" --start 2026-11-09 --lease "%UDC_A08_LEASE%" --publish >> "data\logs\udc_a08_publish.log" 2>&1
if errorlevel 4 set "RC=4"
if errorlevel 2 if not "%RC%"=="4" set "RC=2"
if errorlevel 1 if "%RC%"=="0" set "RC=1"
exit /b 0

