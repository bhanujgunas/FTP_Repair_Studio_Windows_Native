@echo off
setlocal EnableExtensions
title FTP Repair Studio - Install
cd /d "%~dp0"
if not defined FTP_REPAIR_MSYS2_ROOT set "FTP_REPAIR_MSYS2_ROOT=C:\msys64"
set "ROOT=%FTP_REPAIR_MSYS2_ROOT%"
set "BIN=%ROOT%\ucrt64\bin"

echo FTP Repair Studio dependency installer
if not exist "%ROOT%\usr\bin\bash.exe" (
  where winget.exe >nul 2>&1
  if errorlevel 1 (
    echo MSYS2 was not found and winget is unavailable.
    echo Install MSYS2 from https://www.msys2.org/ into %ROOT% and rerun this file.
    exit /b 2
  )
  echo Installing MSYS2...
  winget install --id MSYS2.MSYS2 --exact --accept-package-agreements --accept-source-agreements
  if not exist "%ROOT%\usr\bin\bash.exe" (
    echo MSYS2 installation was not found at %ROOT%.
    exit /b 2
  )
)

set "MSYSTEM=UCRT64"
set "MSYS2_PATH_TYPE=inherit"
echo Updating MSYS2 package database...
"%ROOT%\usr\bin\bash.exe" -lc "pacman -Syu --noconfirm" || echo Initial MSYS2 update returned a code; continuing with the second pass.
"%ROOT%\usr\bin\bash.exe" -lc "pacman -Syu --noconfirm"
if errorlevel 1 exit /b 1
echo Installing Python, NumPy, FFmpeg, and HEVC decoder...
"%ROOT%\usr\bin\bash.exe" -lc "pacman -S --needed --noconfirm mingw-w64-ucrt-x86_64-python mingw-w64-ucrt-x86_64-python-numpy mingw-w64-ucrt-x86_64-ffmpeg mingw-w64-ucrt-x86_64-libde265"
if errorlevel 1 exit /b 1

set "PATH=%BIN%;%PATH%"
set "FTP_REPAIR_DLL_DIR=%BIN%"
set "PYTHONUTF8=1"
if not exist "%BIN%\python.exe" (
  echo Native Python was not installed correctly.
  exit /b 1
)
"%BIN%\python.exe" "%~dp0app\check_runtime.py"
if errorlevel 1 exit /b 1
echo.
echo Installation complete. Run START.cmd or HEADLESS_REPAIR.cmd.
exit /b 0
