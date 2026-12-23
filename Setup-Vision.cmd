@echo off
setlocal
pushd "%~dp0" || exit /b 1
where.exe pwsh.exe >nul 2>&1 || (
  echo Please install PowerShell 7 first: https://aka.ms/powershell
  popd
  pause
  exit /b 1
)
pwsh.exe -NoProfile -File ".\custom\setup-vision.ps1" %*
set "rc=%ERRORLEVEL%"
popd
pause
exit /b %rc%
