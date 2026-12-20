@echo off
setlocal
pushd "%~dp0" || exit /b 1
where.exe uv.exe >nul 2>&1 || (
  echo Install uv first: https://docs.astral.sh/uv/
  goto :fail
)
where.exe pwsh.exe >nul 2>&1 || (
  echo Install PowerShell 7 first: https://aka.ms/powershell
  goto :fail
)
set "target=client-config"
if exist "%target%" set "target=client-config-%RANDOM%-%RANDOM%"
pwsh.exe -NoProfile -NonInteractive -File ".\custom\setup.ps1" -ExportClients "%target%"
if errorlevel 1 goto :fail
echo Config snippets are ready in "%CD%\%target%".
echo Merge only the entry you need. No client settings were changed.
popd
if /I not "%~1"=="--no-pause" pause
exit /b 0
:fail
echo Installation failed. See README.md.
popd
if /I not "%~1"=="--no-pause" pause
exit /b 1
