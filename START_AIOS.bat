@echo off
title AIOS Data Collector
rem Double-click to start. Runs the collector inside WSL Ubuntu as root.
rem Change DISTRO if your WSL distribution has another name (see: wsl -l -v).
set DISTRO=Ubuntu
wsl -d %DISTRO% -u root --cd "%~dp0." -e bash ./run_aios.sh
echo.
pause
