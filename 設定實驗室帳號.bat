@echo off
cd /d "%~dp0"
REM a key for password-less SSH login to the lab server (made once; an existing key is kept)
if not exist "%USERPROFILE%\.ssh\id_ed25519" (
  if not exist "%USERPROFILE%\.ssh" mkdir "%USERPROFILE%\.ssh"
  ssh-keygen -q -t ed25519 -N "" -f "%USERPROFILE%\.ssh\id_ed25519"
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup_ssh.ps1"
pause
