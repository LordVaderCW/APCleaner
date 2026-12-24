@echo off
cd /d "%~dp0"
py -3 -m PyInstaller --noconfirm --clean --onefile --windowed --name APCleaner --manifest app.manifest main.py
if errorlevel 1 pause
