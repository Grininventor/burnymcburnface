@echo off
rem Double-click to read the T7 plugged into this computer (records, cannot fire).
cd /d "%~dp0.."
if not exist .venv\Scripts\python.exe (
  echo Run setup\windows_setup.bat first.
  pause
  exit /b 1
)
.venv\Scripts\python.exe -m staticfire.station --direct %*
if errorlevel 1 pause
