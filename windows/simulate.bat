@echo off
rem Drive simulation: send GPS fixes that pass a camera to the running server.
rem Usage: windows\simulate.bat --lat 37.123456 --lon 127.123456
cd /d "%~dp0.."
set PYTHONUTF8=1
if not exist ".venv\Scripts\gps2cctv.exe" (
    echo gps2cctv is not installed yet. Run windows\install.bat first.
    pause
    exit /b 1
)
if "%~1"=="" (
    echo Usage: windows\simulate.bat --lat LATITUDE --lon LONGITUDE
    echo Run windows\check.bat first. Its last line shows a ready-to-use command.
    pause
    exit /b 1
)
".venv\Scripts\gps2cctv.exe" --config config.toml simulate %*
echo.
pause
