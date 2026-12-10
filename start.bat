@echo off
rem I keep this file ASCII only: cmd reads it in the OEM code page and garbles anything else,
rem so all Russian text lives in app\launcher.py.
setlocal EnableExtensions
rem uv version to install when it is missing; keep in sync with docker/Dockerfile.
set "UV_VERSION=0.13.14"

pushd "%~dp0" || (
    echo Cannot open the program folder: "%~dp0"
    pause
    exit /b 1
)

rem Double click = cmd started with /c and no arguments; then the window must wait before closing.
set "CL=%cmdcmdline:"=%"
set "CL2=%CL:/c =%"
if "%~1"=="" if not "%CL2%"=="%CL%" set "EPIC_CLAIMER_PAUSE=1"

if not defined EPIC_CLAIMER_HOME set "EPIC_CLAIMER_HOME=%LOCALAPPDATA%\Epic-Claimer"
if not defined UV_PROJECT_ENVIRONMENT set "UV_PROJECT_ENVIRONMENT=%EPIC_CLAIMER_HOME%\venv"

call :find_uv
if defined UV_EXE goto run

echo uv (the Python package manager) was not found. Installing it from https://astral.sh/uv ...
set "UV_INSTALL_DIR=%USERPROFILE%\.local\bin"
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/%UV_VERSION%/install.ps1 | iex"
call :find_uv
if defined UV_EXE goto run
echo.
echo Could not install uv. Check your internet connection and run this file again.
echo Manual install: https://docs.astral.sh/uv/getting-started/installation/
goto fail

:run
"%UV_EXE%" run --locked --no-dev app\launcher.py %*
set "RC=%ERRORLEVEL%"
if defined EPIC_CLAIMER_PAUSE (
    echo.
    pause
)
popd
exit /b %RC%

:fail
if defined EPIC_CLAIMER_PAUSE pause
popd
exit /b 1

:find_uv
set "UV_EXE="
for /f "delims=" %%i in ('where uv.exe 2^>nul') do if not defined UV_EXE set "UV_EXE=%%i"
if defined UV_EXE exit /b 0
if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe" & exit /b 0
if exist "%USERPROFILE%\.cargo\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.cargo\bin\uv.exe" & exit /b 0
if exist "%LOCALAPPDATA%\uv\bin\uv.exe" set "UV_EXE=%LOCALAPPDATA%\uv\bin\uv.exe" & exit /b 0
exit /b 0
