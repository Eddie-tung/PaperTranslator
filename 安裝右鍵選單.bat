@echo off
REM Double-click this file in File Explorer (not from Claude: Claude sandboxes the registry).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_context_menu.ps1"
echo.
echo Done. Close all File Explorer windows, then right-click a PDF again.
pause
