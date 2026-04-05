#!/usr/bin/env bash
# =============================================================================
# DEX↔CEX Spread Bot — установка на Linux сервер (Ubuntu/Debian)
# Запуск: bash setup.sh
# =============================================================================

set -euo pipefail

# ── Цвета для вывода ──────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
ok()   { echo -e "${GREEN}[OK]${NC} $*"; }
warn() { echo -e "${YELLOW}[!]${NC}  $*"; }
err()  { echo -e "${RED}[ERR]${NC} $*"; exit 1; }

# ── Конфигурация ──────────────────────────────────────────────────────────────
BOT_DIR="/opt/spread-bot"          # куда устанавливать
BOT_USER="spreadbot"               # системный пользователь
SERVICE_NAME="spread-bot"          # имя systemd сервиса
PYTHON_MIN="3.10"                  # минимальная версия Python

# =============================================================================
echo ""
echo "=========================================="
echo "  DEX-CEX Spread Bot — Server Setup"
echo "=========================================="
echo ""

# ── Проверка root ─────────────────────────────────────────────────────────────
if [[ $EUID -ne 0 ]]; then
    err "Запускайте от root: sudo bash setup.sh"
fi

# ── 1. Системные пакеты ───────────────────────────────────────────────────────
echo ">>> [1/6] Обновление системных пакетов..."
apt-get update -qq
apt-get install -y -qq \
    python3 \
    python3-pip \
    python3-venv \
    python3-dev \
    git \
    curl \
    wget \
    nano \
    screen \
    htop \
    ca-certificates \
    2>/dev/null
ok "Системные пакеты установлены"

# ── Проверка версии Python ────────────────────────────────────────────────────
PYTHON_BIN=$(command -v python3.12 || command -v python3.11 || command -v python3.10 || command -v python3)
PYTHON_VER=$($PYTHON_BIN --version 2>&1 | grep -oP '\d+\.\d+' | head -1)

# Сравнение версий
python_ok() {
    python3 -c "import sys; sys.exit(0 if sys.version_info >= (${PYTHON_MIN//./, }) else 1)" 2>/dev/null
}
if ! python_ok; then
    warn "Python ${PYTHON_VER} найден, нужен ${PYTHON_MIN}+. Устанавливаем Python 3.11..."
    apt-get install -y -qq software-properties-common
    add-apt-repository -y ppa:deadsnakes/ppa
    apt-get update -qq
    apt-get install -y -qq python3.11 python3.11-venv python3.11-dev
    PYTHON_BIN="python3.11"
fi
ok "Python: $($PYTHON_BIN --version)"

# ── 2. Системный пользователь ─────────────────────────────────────────────────
echo ""
echo ">>> [2/6] Создание системного пользователя ${BOT_USER}..."
if ! id "$BOT_USER" &>/dev/null; then
    useradd --system --shell /usr/sbin/nologin --home-dir "$BOT_DIR" --create-home "$BOT_USER"
    ok "Пользователь ${BOT_USER} создан"
else
    ok "Пользователь ${BOT_USER} уже существует"
fi

# ── 3. Директория и файлы ──────────────────────────────────────────────────────
echo ""
echo ">>> [3/6] Настройка директории ${BOT_DIR}..."
mkdir -p "$BOT_DIR"
mkdir -p "$BOT_DIR/logs"

# Копируем файлы (если запускаем из директории бота)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$SCRIPT_DIR/main.py" ]]; then
    cp -r "$SCRIPT_DIR"/* "$BOT_DIR/" 2>/dev/null || true
    ok "Файлы скопированы из ${SCRIPT_DIR}"
else
    warn "main.py не найден рядом со скриптом. Скопируйте файлы вручную в ${BOT_DIR}"
fi

chown -R "$BOT_USER":"$BOT_USER" "$BOT_DIR"
ok "Директория готова: ${BOT_DIR}"

# ── 4. Python окружение и зависимости ─────────────────────────────────────────
echo ""
echo ">>> [4/6] Установка Python зависимостей..."
VENV_DIR="$BOT_DIR/venv"

if [[ ! -d "$VENV_DIR" ]]; then
    $PYTHON_BIN -m venv "$VENV_DIR"
    ok "Виртуальное окружение создано: ${VENV_DIR}"
fi

"$VENV_DIR/bin/pip" install --quiet --upgrade pip

"$VENV_DIR/bin/pip" install \
    "aiohttp>=3.9.0" \
    "aiogram>=3.7.0,<4.0.0" \
    "python-dotenv>=1.0.0"

ok "Зависимости установлены:"
"$VENV_DIR/bin/pip" show aiohttp aiogram python-dotenv \
    | grep -E "^(Name|Version)" \
    | paste - - \
    | awk '{printf "    %-20s %s\n", $2, $4}'

chown -R "$BOT_USER":"$BOT_USER" "$VENV_DIR"

# ── 5. Файл .env ──────────────────────────────────────────────────────────────
echo ""
echo ">>> [5/6] Настройка .env..."
ENV_FILE="$BOT_DIR/.env"
if [[ ! -f "$ENV_FILE" ]]; then
    cat > "$ENV_FILE" <<'EOF'
# Telegram бот
TG_BOT_TOKEN=
# TG_CHAT_ID — не нужен, берётся автоматически при /start

# Bybit API (опционально — только для чтения цен через REST)
BYBIT_API_KEY=
BYBIT_API_SECRET=

# MEXC API (опционально)
MEXC_API_KEY=
MEXC_API_SECRET=
EOF
    chown "$BOT_USER":"$BOT_USER" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    warn ".env создан — ЗАПОЛНИТЕ TG_BOT_TOKEN: nano ${ENV_FILE}"
else
    ok ".env уже существует"
fi

# ── 6. systemd сервис ─────────────────────────────────────────────────────────
echo ""
echo ">>> [6/6] Создание systemd сервиса..."
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=DEX-CEX Spread Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${BOT_USER}
WorkingDirectory=${BOT_DIR}
ExecStart=${VENV_DIR}/bin/python main.py
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal
SyslogIdentifier=${SERVICE_NAME}

# Таймаут на graceful shutdown
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
ok "Сервис создан: ${SERVICE_FILE}"

# ── Итог ─────────────────────────────────────────────────────────────────────
echo ""
echo "=========================================="
echo -e "  ${GREEN}Установка завершена!${NC}"
echo "=========================================="
echo ""
echo "Следующие шаги:"
echo ""
echo "  1. Заполните токен бота:"
echo "     nano ${ENV_FILE}"
echo ""
echo "  2. Запустите бот:"
echo "     systemctl start ${SERVICE_NAME}"
echo "     systemctl enable ${SERVICE_NAME}   # автозапуск при перезагрузке"
echo ""
echo "  3. Проверьте логи:"
echo "     journalctl -u ${SERVICE_NAME} -f"
echo ""
echo "  Управление:"
echo "     systemctl stop    ${SERVICE_NAME}   # остановить"
echo "     systemctl restart ${SERVICE_NAME}   # перезапустить"
echo "     systemctl status  ${SERVICE_NAME}   # статус"
echo ""
