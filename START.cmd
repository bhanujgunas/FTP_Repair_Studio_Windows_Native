@echo off
setlocal EnableExtensions
title FTP Repair Studio
cd /d "%~dp0"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUTF8=1"
set "PYTHONUNBUFFERED=1"
set "OPENBLAS_NUM_THREADS=1"
set "OPENBLAS_DEFAULT_NUM_THREADS=1"
set "GOTO_NUM_THREADS=1"
set "OMP_NUM_THREADS=1"
set "OMP_THREAD_LIMIT=1"
set "OPENBLAS_MAIN_FREE=1"
set "FTP_ACCURACY_DEFAULT=1"
if not defined FTP_REPAIR_MSYS2_ROOT set "FTP_REPAIR_MSYS2_ROOT=C:\msys64"
set "ROOT=%FTP_REPAIR_MSYS2_ROOT%"
set "PYTHON=%ROOT%\ucrt64\bin\python.exe"
set "FTP_REPAIR_DLL_DIR=%ROOT%\ucrt64\bin"
set "PATH=%FTP_REPAIR_DLL_DIR%;%PATH%"
if not exist "%~dp0app\server.py" goto incomplete
if not exist "%~dp0app\static\index.html" goto incomplete
echo FTP Repair Studio - Checking Windows components...
if not exist "%PYTHON%" goto install
if not exist "%FTP_REPAIR_DLL_DIR%\ffmpeg.exe" goto install
if not exist "%FTP_REPAIR_DLL_DIR%\ffprobe.exe" goto install
"%PYTHON%" "%~dp0app\check_runtime.py"
if not errorlevel 1 goto launch
:install
if /i "%~1"=="--check" exit /b 1
echo Setup needs internet to install or update MSYS2, Python, NumPy and video codecs.
choice /C YN /N /M "Install these components now? [Y/N] "
if errorlevel 2 exit /b 1
if errorlevel 1 goto approved
exit /b 1
:approved
call :setup
if errorlevel 1 exit /b 1
:launch
if /i "%~1"=="--check" exit /b 0
echo Keep this window open. Press Ctrl+C to stop.
echo Open http://127.0.0.1:8766 manually when you want to use the UI.
if not exist "%~dp0input" mkdir "%~dp0input"
"%PYTHON%" "%~dp0app\server.py" --no-open --input "%~dp0input" --workers 10 --port 8766 --data "%~dp0Queue" %*
if not errorlevel 1 exit /b 0
echo Could not run the server. Check whether the app is already open.
pause
exit /b 1
:incomplete
echo Extract the complete ZIP before starting. Keep START.cmd beside the app folder.
pause
exit /b 1
:setup
if exist "%ROOT%\usr\bin\bash.exe" goto update
where winget.exe >nul 2>&1
if errorlevel 1 goto manual
echo Installing the MSYS2 native Windows package manager...
winget install --id MSYS2.MSYS2 --exact --accept-package-agreements --accept-source-agreements
if not exist "%ROOT%\usr\bin\bash.exe" goto manual
:update
echo.
echo [1/3] Updating the native Windows package manager...
set "MSYSTEM=UCRT64"
set "MSYS2_PATH_TYPE=inherit"
"%ROOT%\usr\bin\bash.exe" -lc "pacman -Syu --noconfirm"
rem A core runtime update can terminate the first MSYS2 session. Start it again.
"%ROOT%\usr\bin\bash.exe" -lc "pacman -Syu --noconfirm"
if errorlevel 1 goto fail
echo.
echo [2/3] Installing native Windows Python, NumPy and video codecs...
"%ROOT%\usr\bin\bash.exe" -lc "pacman -S --needed --noconfirm mingw-w64-ucrt-x86_64-python mingw-w64-ucrt-x86_64-python-numpy mingw-w64-ucrt-x86_64-ffmpeg mingw-w64-ucrt-x86_64-libde265"
if errorlevel 1 goto fail
echo.
echo [3/3] Checking native runtime...
set "PATH=%ROOT%\ucrt64\bin;%PATH%"
set "FTP_REPAIR_DLL_DIR=%ROOT%\ucrt64\bin"
set "PYTHONUTF8=1"
"%ROOT%\ucrt64\bin\python.exe" "%~dp0app\check_runtime.py"
if errorlevel 1 goto fail
echo.
echo Setup complete.
exit /b 0
:manual
echo.
echo MSYS2 was not found at "%ROOT%".
echo Download its Windows installer from https://www.msys2.org/
echo Install to C:\msys64, or set FTP_REPAIR_MSYS2_ROOT to your chosen path,
echo then run this setup again. MSYS2 is a native Windows package manager.
pause
exit /b 1
:fail
echo.
echo Setup failed. Review the error above and rerun START.cmd.
echo You may need to close other MSYS2 windows after a runtime update.
pause
exit /b 1
