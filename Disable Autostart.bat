@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\setup_shortcuts.ps1" -DisableAutostart
pause
