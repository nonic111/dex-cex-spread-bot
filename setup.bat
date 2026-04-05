@echo off
title Setup
cd /d "%~dp0"

echo.
echo  === DEX-CEX Spread Bot Setup ===
echo.

:: -------------------------------------------------------
:: 1. Python check
:: -------------------------------------------------------
echo [1/4] Checking Python...

python --version >nul 2>&1
if %errorlevel%==0 goto :have_python

py -3 --version >nul 2>&1
if %errorlevel%==0 (
    set PYTHON=py -3
    goto :have_python
)

:: -------------------------------------------------------
:: Python not found - download via PowerShell
:: -------------------------------------------------------
echo Python not found. Downloading Python 3.12...
echo.

set INSTALLER=%TEMP%\python312.exe
set URL=https://www.python.org/ftp/python/3.12.7/python-3.12.7-amd64.exe

echo Downloading (this may take 1-2 minutes)...
powershell -NoProfile -Command "try { (New-Object Net.WebClient).DownloadFile('%URL%', '%INSTALLER%'); exit 0 } catch { exit 1 }"

if not exist "%INSTALLER%" (
    echo.
    echo FAILED to download Python.
    echo.
    echo Please install manually:
    echo   1. Open: https://www.python.org/downloads/
    echo   2. Download Python 3.12
    echo   3. Run installer, CHECK "Add python.exe to PATH"
    echo   4. Run setup.bat again
    echo.
    pause
    exit /b 1
)

echo Download OK. Running installer...
"%INSTALLER%" /quiet InstallAllUsers=0 PrependPath=1 Include_launcher=1 Include_test=0

if %errorlevel% neq 0 (
    echo Silent install failed. Running interactive installer...
    "%INSTALLER%"
)

echo.
echo Python installed!
echo Please CLOSE this window and run setup.bat again.
echo (Windows needs to reload PATH)
echo.
pause
exit /b 0

:: -------------------------------------------------------
:: Have Python - setup venv and packages
:: -------------------------------------------------------
:have_python
if not defined PYTHON set PYTHON=python
echo Found: & %PYTHON% --version
echo.

:: -------------------------------------------------------
:: 2. venv
:: -------------------------------------------------------
echo [2/4] Creating virtual environment...
if not exist "venv\Scripts\python.exe" (
    %PYTHON% -m venv venv
    if %errorlevel% neq 0 (
        echo ERROR creating venv
        pause
        exit /b 1
    )
)
echo Done.
echo.

:: -------------------------------------------------------
:: 3. Install packages
:: -------------------------------------------------------
echo [3/4] Installing packages...
echo.
venv\Scripts\python.exe -m pip install --upgrade pip --quiet

echo   aiohttp...
venv\Scripts\python.exe -m pip install "aiohttp>=3.9.0" --quiet

echo   aiogram...
venv\Scripts\python.exe -m pip install "aiogram>=3.7.0,<4.0.0" --quiet

echo   python-dotenv...
venv\Scripts\python.exe -m pip install "python-dotenv>=1.0.0" --quiet

echo.
echo Installed versions:
venv\Scripts\python.exe -m pip show aiohttp aiogram python-dotenv | findstr "Name Version"
echo.

:: -------------------------------------------------------
:: 4. .env file
:: -------------------------------------------------------
echo [4/4] Config...
if not exist ".env" (
    (echo TG_BOT_TOKEN=) > .env
    (echo BYBIT_API_KEY=) >> .env
    (echo BYBIT_API_SECRET=) >> .env
    (echo MEXC_API_KEY=) >> .env
    (echo MEXC_API_SECRET=) >> .env
    echo .env created.
) else (
    echo .env already exists.
)

if not exist "logs" mkdir logs

:: start_bot.bat
(
    echo @echo off
    echo cd /d "%%~dp0"
    echo venv\Scripts\python.exe main.py
    echo pause
) > start_bot.bat

:: -------------------------------------------------------
:: Done
:: -------------------------------------------------------
echo.
echo =========================================
echo  Setup complete!
echo =========================================
echo.
echo  Next steps:
echo    1. Open .env - fill in TG_BOT_TOKEN
echo    2. Double-click start_bot.bat to run
echo.

set /p OPEN="Open .env now? (y/n): "
if /i "%OPEN%"=="y" notepad .env

pause
