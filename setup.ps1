# =============================================================================
# DEX-CEX Spread Bot — установка на Windows
# Запуск: правая кнопка -> "Запустить с помощью PowerShell"
# Или из консоли: powershell -ExecutionPolicy Bypass -File setup.ps1
# =============================================================================

$ErrorActionPreference = "Stop"
$BOT_DIR = Split-Path -Parent $MyInvocation.MyCommand.Path

function ok   { param($msg) Write-Host "[OK]  $msg" -ForegroundColor Green }
function warn { param($msg) Write-Host "[!]   $msg" -ForegroundColor Yellow }
function info { param($msg) Write-Host "      $msg" -ForegroundColor Cyan }
function err  { param($msg) Write-Host "[ERR] $msg" -ForegroundColor Red; Read-Host "Нажмите Enter для выхода"; exit 1 }

Write-Host ""
Write-Host "==========================================" -ForegroundColor Cyan
Write-Host "  DEX-CEX Spread Bot — Windows Setup" -ForegroundColor Cyan
Write-Host "==========================================" -ForegroundColor Cyan
Write-Host ""

# =============================================================================
# 1. Проверка Python
# =============================================================================
Write-Host ">>> [1/4] Проверка Python..."

$pythonCmd = $null
foreach ($cmd in @("python", "python3", "py")) {
    try {
        $ver = & $cmd --version 2>&1
        if ($ver -match "Python (\d+)\.(\d+)") {
            $major = [int]$Matches[1]
            $minor = [int]$Matches[2]
            if ($major -eq 3 -and $minor -ge 10) {
                $pythonCmd = $cmd
                ok "Python $($Matches[0]) найден"
                break
            } else {
                warn "Python $($Matches[0]) — нужен 3.10+, продолжаем поиск..."
            }
        }
    } catch { }
}

if (-not $pythonCmd) {
    warn "Python 3.10+ не найден. Устанавливаем через winget..."

    # Проверить winget
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        err ("winget не найден.`n" +
             "Установите Python вручную: https://www.python.org/downloads/`n" +
             "Нужна версия 3.10 или выше. Поставьте галочку 'Add to PATH'.")
    }

    winget install --id Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements
    # Обновить PATH в текущей сессии
    $env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" +
                [System.Environment]::GetEnvironmentVariable("Path","User")

    # Проверить снова
    foreach ($cmd in @("python", "py")) {
        try {
            $ver = & $cmd --version 2>&1
            if ($ver -match "Python 3\.1[0-9]") {
                $pythonCmd = $cmd
                ok "Python установлен: $ver"
                break
            }
        } catch { }
    }
    if (-not $pythonCmd) {
        err ("Python установлен, но недоступен в PATH.`n" +
             "Перезапустите PowerShell и запустите setup.ps1 снова.")
    }
}

# =============================================================================
# 2. Виртуальное окружение
# =============================================================================
Write-Host ""
Write-Host ">>> [2/4] Создание виртуального окружения..."

$venvDir = Join-Path $BOT_DIR "venv"
if (-not (Test-Path $venvDir)) {
    & $pythonCmd -m venv $venvDir
    ok "venv создан: $venvDir"
} else {
    ok "venv уже существует: $venvDir"
}

$pip    = Join-Path $venvDir "Scripts\pip.exe"
$python = Join-Path $venvDir "Scripts\python.exe"

# =============================================================================
# 3. Установка зависимостей
# =============================================================================
Write-Host ""
Write-Host ">>> [3/4] Установка зависимостей..."

& $pip install --quiet --upgrade pip
ok "pip обновлён"

$packages = @(
    "aiohttp>=3.9.0",
    "aiogram>=3.7.0,<4.0.0",
    "python-dotenv>=1.0.0"
)

foreach ($pkg in $packages) {
    Write-Host "  Устанавливаем $pkg ..." -NoNewline
    & $pip install --quiet $pkg
    Write-Host " OK" -ForegroundColor Green
}

# Показать версии
Write-Host ""
info "Установленные пакеты:"
& $pip show aiohttp aiogram python-dotenv 2>$null |
    Select-String "^(Name|Version)" |
    ForEach-Object { "    $_" } |
    Write-Host -ForegroundColor Cyan

# =============================================================================
# 4. Файл .env
# =============================================================================
Write-Host ""
Write-Host ">>> [4/4] Проверка .env..."

$envFile = Join-Path $BOT_DIR ".env"
if (-not (Test-Path $envFile)) {
    @"
# Telegram бот
TG_BOT_TOKEN=
# TG_CHAT_ID — не нужен, берётся автоматически при /start

# Bybit API (опционально)
BYBIT_API_KEY=
BYBIT_API_SECRET=

# MEXC API (опционально)
MEXC_API_KEY=
MEXC_API_SECRET=
"@ | Set-Content $envFile -Encoding UTF8
    warn ".env создан — заполните TG_BOT_TOKEN!"
    info "Путь: $envFile"
} else {
    ok ".env уже существует"
}

# =============================================================================
# Создание .bat ярлыков для запуска
# =============================================================================

# start_bot.bat — обычный запуск
$startBat = Join-Path $BOT_DIR "start_bot.bat"
@"
@echo off
cd /d "%~dp0"
venv\Scripts\python.exe main.py
pause
"@ | Set-Content $startBat -Encoding ASCII
ok "Создан: start_bot.bat"

# start_bot_hidden.vbs — запуск без окна (фоновый)
$vbsFile = Join-Path $BOT_DIR "start_bot_hidden.vbs"
@"
Set WshShell = CreateObject("WScript.Shell")
WshShell.Run "cmd /c cd /d """ & CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName) & """ && venv\Scripts\python.exe main.py >> logs\bot.log 2>&1", 0, False
"@ | Set-Content $vbsFile -Encoding ASCII
ok "Создан: start_bot_hidden.vbs  (запуск без окна, лог -> logs\bot.log)"

# logs директория
$logsDir = Join-Path $BOT_DIR "logs"
if (-not (Test-Path $logsDir)) {
    New-Item -ItemType Directory -Path $logsDir | Out-Null
    ok "Создана папка logs\"
}

# =============================================================================
# Итог
# =============================================================================
Write-Host ""
Write-Host "==========================================" -ForegroundColor Green
Write-Host "  Установка завершена!" -ForegroundColor Green
Write-Host "==========================================" -ForegroundColor Green
Write-Host ""
Write-Host "Следующие шаги:" -ForegroundColor White
Write-Host ""
Write-Host "  1. Заполните TG_BOT_TOKEN в файле:" -ForegroundColor Yellow
Write-Host "     $envFile" -ForegroundColor Cyan
Write-Host ""
Write-Host "  2. Запуск бота:" -ForegroundColor Yellow
Write-Host "     start_bot.bat          — с окном (видно логи)" -ForegroundColor Cyan
Write-Host "     start_bot_hidden.vbs   — без окна (фоновый режим)" -ForegroundColor Cyan
Write-Host ""
Write-Host "  3. Автозапуск при старте Windows:" -ForegroundColor Yellow
Write-Host "     Скопируйте ярлык start_bot_hidden.vbs в:" -ForegroundColor Cyan
Write-Host "     shell:startup  (Win+R -> shell:startup)" -ForegroundColor Cyan
Write-Host ""

Read-Host "Нажмите Enter для выхода"
