@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem Python 在 Windows 默认用 cp1252/cp936 输出，中文 print 会 UnicodeEncodeError
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

if not exist "results" mkdir "results"

where python >nul 2>&1
if errorlevel 1 (
  set "PY=py -3"
) else (
  set "PY=python"
)

echo ============================================================
echo  Running all test suites, log -^> results\test_log.txt
echo ============================================================
%PY% run_all_tests.py --all --json results\test_report.json > "results\test_log.txt" 2>&1
set RC=%ERRORLEVEL%

type "results\test_log.txt"

echo.
echo ------------------------------------------------------------
echo  ExitCode=%RC%   Log: results\test_log.txt
echo ------------------------------------------------------------
pause
