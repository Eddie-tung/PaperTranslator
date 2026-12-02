@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_context_menu.ps1" -Uninstall
pause
