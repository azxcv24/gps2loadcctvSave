@echo off
rem Start gps2cctv (GPS receiver + automatic CCTV recording). Close this window to stop.
cd /d "%~dp0.."
set PYTHONUTF8=1
title gps2cctv
if not exist ".venv\Scripts\gps2cctv.exe" (
    echo gps2cctv is not installed yet. Run windows\install.bat first.
    pause
    exit /b 1
)
".venv\Scripts\gps2cctv.exe" --config config.toml serve
echo.
pause
