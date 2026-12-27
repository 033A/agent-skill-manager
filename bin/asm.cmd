@echo off
setlocal
for %%I in ("%~dp0..") do set "APP_DIR=%%~fI"

if defined PYTHONPATH (
  set "PYTHONPATH=%APP_DIR%;%PYTHONPATH%"
) else (
  set "PYTHONPATH=%APP_DIR%"
)

where py >nul 2>nul
if %ERRORLEVEL% equ 0 (
  py -3 "%APP_DIR%\core\launcher.py" %*
  exit /b %ERRORLEVEL%
)

where python >nul 2>nul
if %ERRORLEVEL% equ 0 (
  python "%APP_DIR%\core\launcher.py" %*
  exit /b %ERRORLEVEL%
)

where python3 >nul 2>nul
if %ERRORLEVEL% equ 0 (
  python3 "%APP_DIR%\core\launcher.py" %*
  exit /b %ERRORLEVEL%
)

echo Error: Python 3.11+ is required but was not found on PATH. 1>&2
exit /b 1
