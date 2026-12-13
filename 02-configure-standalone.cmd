@echo off
cd /d "%~dp0"
"%~dp0.venv\Scripts\python.exe" "%~dp0deployment\source\configure_standalone.py"
pause
