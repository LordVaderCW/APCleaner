@echo off
cd /d "%~dp0"
py -3 -m PyInstaller --noconfirm --clean --onefile --windowed --name APCleaner --manifest app.manifest main.py
if errorlevel 1 goto failed
py -3 -m PyInstaller --noconfirm --clean --onedir --windowed --name APCleaner-Folder --manifest app.manifest main.py
if errorlevel 1 goto failed
exit /b 0
:failed
pause
exit /b 1
