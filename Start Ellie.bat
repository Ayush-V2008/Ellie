@echo off
setlocal
cd /d "%~dp0"

if not exist "logs" mkdir "logs"

if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "ellie.py" %*
    exit /b 0
)

echo Could not find .venv\Scripts\pythonw.exe>> "logs\ellie.log"
exit /b 1
