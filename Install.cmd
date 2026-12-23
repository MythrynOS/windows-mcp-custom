@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "mode="
set "pauseAfter=1"
:options
if "%~1"=="" goto :ready
if /I "%~1"=="--standard" (
  set "mode=-StandardDesktop"
) else if /I "%~1"=="--no-pause" (
  set "pauseAfter=0"
) else (
  echo Usage: Install.cmd [--standard] [--no-pause]
  goto :fail
)
shift
goto :options
:ready
if not defined mode echo Default: request administrator access via signed gsudo on connection. Use --standard for current permissions.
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
pwsh.exe -NoProfile -NonInteractive -File ".\custom\setup.ps1" -ExportClients "%target%" %mode%
if errorlevel 1 goto :fail
echo Config snippets are ready in "%CD%\%target%".
echo Merge only the entry you need. No client settings were changed.
echo.
if exist "%USERPROFILE%\.windows-mcp\vision.toml" (
  echo [OK] Optional Fast Vision config detected: "%USERPROFILE%\.windows-mcp\vision.toml"
) else (
  echo [Optional] Want faster visual click/drag/check without heavy screenshot round-trips?
  echo            Run "Setup-Vision.cmd" ^(10s setup, supports free ModelScope Qwen3.8-Flash-Next^).
  echo            Completely optional - Windows-MCP works normally without it.
)
popd
if "%pauseAfter%"=="1" pause
exit /b 0
:fail
echo Installation failed. See README.md.
popd
if "%pauseAfter%"=="1" pause
exit /b 1
