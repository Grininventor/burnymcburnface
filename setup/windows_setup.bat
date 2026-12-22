@echo off
rem Double-click once to set up this folder on Windows. Needs Python 3.11+ (python.org)
rem and LabJack's LJM driver (link below).
cd /d "%~dp0.."
where py >nul 2>nul
if errorlevel 1 (
  echo Python is missing. Install Python 3.11 or newer from https://www.python.org/downloads/windows/
  echo then run this again.
  goto end
)
py -3 -c "import sys; sys.exit(sys.version_info < (3, 11))"
if errorlevel 1 (
  echo Python 3.11 or newer is needed. Install it from https://www.python.org/downloads/windows/
  goto end
)
if not exist .venv py -3 -m venv .venv
if errorlevel 1 goto failed
.venv\Scripts\python.exe -m pip install -r requirements-station.txt -r requirements-stand-t7.txt
if errorlevel 1 goto failed
if not exist config.toml copy config.t7.example.toml config.toml >nul
echo.
echo Checking the T7...
.venv\Scripts\python.exe -m staticfire.t7check
echo.
echo If the LJM driver is missing, install the Windows "Release" version from
echo https://support.labjack.com/docs/ljm-software-installer-windows
echo Then start the program with setup\windows_start.bat
goto end
:failed
echo Setup failed, see the messages above.
:end
pause
