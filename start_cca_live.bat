@echo off
cd /d "%~dp0"
python run_cca_live.py %*
if errorlevel 1 pause
