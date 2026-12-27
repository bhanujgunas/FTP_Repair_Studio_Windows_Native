@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "PYTHONDONTWRITEBYTECODE=1"
if not defined FTP_REPAIR_MSYS2_ROOT set "FTP_REPAIR_MSYS2_ROOT=C:\msys64"
set "FTP_REPAIR_DLL_DIR=%FTP_REPAIR_MSYS2_ROOT%\ucrt64\bin"
set "PATH=%FTP_REPAIR_DLL_DIR%;%PATH%"
if not exist "%~dp0app\headless.py" (
  echo Missing app\headless.py
  exit /b 2
)
if "%~1"=="" (
  echo Usage: HEADLESS_REPAIR.cmd input_folder output_folder [options]
  exit /b 2
)
if "%~2"=="" (
  echo Usage: HEADLESS_REPAIR.cmd input_folder output_folder [options]
  exit /b 2
)
if not exist "%FTP_REPAIR_DLL_DIR%\python.exe" (
  echo Missing MSYS2 Python at %FTP_REPAIR_DLL_DIR%\python.exe. Run START.cmd setup first.
  exit /b 2
)
if not exist "%~2" mkdir "%~2"
"%FTP_REPAIR_DLL_DIR%\python.exe" "%~dp0app\headless.py" --input "%~1" --output "%~2" --workers 10 --mode deep --gpu distributed-accurate %3 %4 %5 %6 %7 %8 %9
exit /b %errorlevel%
