"""
Все настройки бота в одном месте.
"""

import os
from dotenv import load_dotenv

load_dotenv()

# API ключи
BYBIT_API_KEY    = os.getenv("BYBIT_API_KEY", "")
BYBIT_API_SECRET = os.getenv("BYBIT_API_SECRET", "")
MEXC_API_KEY     = os.getenv("MEXC_API_KEY", "")
MEXC_API_SECRET  = os.getenv("MEXC_API_SECRET", "")
BIRDEYE_API_KEY  = os.getenv("BIRDEYE_API_KEY", "")   # https://birdeye.so → Developer

# Сканер
SCAN_INTERVAL_SEC = 15
MIN_SPREAD_LOG_PCT = 3.0
MIN_SPREAD_ALERT_PCT = 5.0

# Фильтры токенов
MIN_CEX_VOLUME_24H = 50_000
MAX_TOKENS = 600
MIN_POOL_LIQUIDITY_USD = 10_000   # минимальная ликвидность для address-батч запросов
MIN_SEARCH_POOL_LIQUIDITY_USD = 50_000  # строже для search (менее надёжный источник)
MIN_POOL_VOLUME_24H_USD = 1_000  # объём пула за 24ч — мёртвые пулы отфильтровываются
MIN_POOL_TXNS_24H = 10           # транзакций за 24ч (buys+sells) — меньше = мёртвый пул

# Фильтрация ложных спредов
MAX_VALID_SPREAD_PCT = 500.0      # спред > этого = ошибка данных, пропустить
SUSPICIOUS_SPREAD_PCT = 100.0     # спред > этого = пометить как needs_review
# Для search результатов: если DEX/CEX отличаются в N раз → data_error (не тот токен)
MAX_SEARCH_SPREAD_RATIO = 3.0     # 3x = спред ~200%; снизьте до 2.0 если много ложных

# Пути
TOKENS_FILE = "tokens.json"
LOG_DIR = "logs"
SPREADS_LOG = "logs/spreads.jsonl"

# HTTP настройки
REQUEST_TIMEOUT_SEC = 10
RATE_LIMIT_SLEEP_SEC = 1.5

# WebSocket
WS_RECONNECT_DELAY_SEC = 3
WS_HEARTBEAT_INTERVAL_SEC = 20
BYBIT_WS_WARMUP_SEC = 5        # ждать после REST snapshot перед первым циклом

# Сканеры
ENABLE_MEXC = True              # False если contract.mexc.com недоступен

# ── Фаза 2 ────────────────────────────────────────────────────────────────────

# Telegram
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "")
_tg_chat_raw = os.getenv("TG_CHAT_ID", "0")
TG_CHAT_ID   = int(_tg_chat_raw) if _tg_chat_raw.lstrip("-").isdigit() else 0

# Алерты
ALERT_COOLDOWN_SEC      = 300    # не чаще 1 алерта на токен раз в 5 мин
ONLY_VERIFIED_ALERTS    = True   # алерты только для verified/partially_verified

# Shadow сделки — базовые параметры
SHADOW_DEFAULT_SIZE_USD        = 5.0
SHADOW_DEFAULT_LEVERAGE        = 3
SHADOW_STOP_LOSS_PCT           = 8.0    # быстрый выход из убыточных
SHADOW_TAKE_PROFIT_SPREAD_PCT  = 2.0   # фиксировать прибыль раньше
SHADOW_MAX_DURATION_HOURS      = 4
SHADOW_MAX_POSITIONS           = 3
SHADOW_LOG                     = "logs/shadow_trades.jsonl"

# Shadow авто-торговля (48ч тест с $100 виртуальным депозитом)
SHADOW_AUTO_TRADE              = True
SHADOW_BALANCE_USD             = 100.0        # стартовый виртуальный депозит
SHADOW_AUTO_SIZE_USD           = 15.0         # размер сделки при режиме "fixed"
SHADOW_AUTO_SIZE_MODE          = "pct_balance" # "fixed" | "pct_balance"
SHADOW_AUTO_SIZE_PCT           = 10.0          # % от текущего баланса при pct_balance
SHADOW_AUTO_SIZE_MIN_USD       = 3.0           # минимум при pct_balance
SHADOW_AUTO_SIZE_MAX_USD       = 20.0          # максимум при pct_balance
SHADOW_AUTO_LEVERAGE           = 3
SHADOW_MIN_SPREAD_AUTO_PCT     = 8.0          # мин спред для автосделки
SHADOW_MIN_SPREAD_PARTIAL_PCT  = 8.0         # мин спред для partially_verified (было 10)
SHADOW_ONLY_VERIFIED_AUTO      = True         # только "verified" для автосделок

# Дневные лимиты
SHADOW_DAILY_LOSS_LIMIT_USD    = 15.0         # макс убыток $15/день
SHADOW_DAILY_MAX_TRADES        = 15           # макс сделок в день
SHADOW_TRADE_COOLDOWN_SEC      = 600          # 10 мин cooldown на токен (было 15)

# Реалистичные торговые расходы
SHADOW_TAKER_FEE_PCT           = 0.1          # 0.1% taker fee от notional
SHADOW_SLIPPAGE_PCT            = 0.2          # базовый slippage per side (без bid-ask и импакта)
SHADOW_BID_ASK_SPREAD_PCT      = 0.1          # полный bid-ask spread CEX (0.05% с каждой стороны)
SHADOW_SLIPPAGE_IMPACT         = 0.3          # коэф. ценового импакта: notional/dex_liq * коэф = %
SHADOW_FUNDING_RATE_8H_PCT     = 0.01         # базовый funding rate per 8h период

# Периодические отчёты
SHADOW_REPORT_INTERVAL_HOURS   = 6            # отчёт каждые 6 часов
SHADOW_TEST_DURATION_HOURS     = 48           # финальный отчёт через 48ч

# CoinGecko
COINGECKO_UPDATE_INTERVAL_SEC  = 60    # обновлять раз в 60 сек
COINGECKO_VERIFY_THRESHOLD_PCT = 5.0   # верифицировать только спреды > этого %
COINGECKO_CONFIRM_THRESHOLD    = 3.0   # %, в пределах которого CG "подтверждает" цену

# Дневной отчёт
DAILY_REPORT_HOUR = 22  # UTC

# Дашборд
DASHBOARD_PORT = 8080

# ── Постоянный блоклист символов ──────────────────────────────────────────────
# Токены где DEX и CEX торгуют РАЗНЫЕ активы с одним тикером
# (стейблкоин FRAX != Frax Share FXS; LINA ≠ LINA другой токен, и т.п.)
# Добавлять вручную после подтверждения несоответствия.
SYMBOL_BLACKLIST: set[str] = {
    "FRAX",      # DexScreener: FRAX stablecoin; Bybit: Frax Share (FXS) — разные токены
    "DOG",       # стабильный 58%+ спред часами — DEX/CEX торгуют разными токенами
    "SPACE",     # 332% спред, ликвидность $21K — ложный
    "NAORIS",    # 99.9% циклов, avg 16.5% — стабильный ложный спред
    "TREE",      # стабильный 240% спред — DEX/CEX торгуют разными токенами
    "MET",       # 357.9% CG≈DEX но Bybit торгует другим MET — разные токены
    "OBT",       # стабильный 88%+ спред — разные токены
    "KAS",       # стабильный 37%+ спред, CG data_error
    "BABYDOGE",  # стабильный 19%+ спред — ложный (разные decimals/контракты)
    "BNB",       # стабильный 9%+ спред — wrapped BNB на ETH ≠ нативный BNB
    "GIGGLE",    # стабильный 5%+ спред — stable_false
    "1INCH",     # стабильный 5%+ спред — stable_false
    "ZK",        # GeckoTerminal цена замёрла, 16 убыточных сделок подряд — стабильный ложный спред
}

# Максимальный спред для авто-торговли. Реальные арбитражные спреды 5-20%.
# Спреды >50% почти всегда означают разные токены с одним тикером.
MAX_AUTO_TRADE_SPREAD_PCT = 50.0

# ── Детектор стабильных ложных спредов ────────────────────────────────────────

# Через сколько часов stable_false → автоматически в blacklist
AUTO_BLACKLIST_AFTER_HOURS = 3.0

# Search-запросы к DexScreener делать раз в N циклов (не каждый цикл)
# При интервале 15с: 20 циклов = 5 минут
SEARCH_EVERY_N_CYCLES = 40

# Подтверждение спреда: N циклов подряд выше порога перед открытием сделки
SPREAD_CONFIRM_CYCLES        = 2   # для addr/gecko/birdeye/jupiter (свежие данные)
SPREAD_CONFIRM_CYCLES_SEARCH = 3   # для search (кэш 10 мин — нужно больше уверенности)

# PriceHistory: минимум уникальных DEX цен за окно чтобы считать пул живым
PRICE_ALIVE_MIN_UNIQUE = 2

# ── GeckoTerminal (параллельный DEX источник) ─────────────────────────────────
GECKO_TERMINAL_ENABLED           = True
GECKO_TERMINAL_CACHE_TTL         = 30   # секунд
GECKO_TERMINAL_UPDATE_INTERVAL   = 3    # запускать каждые N циклов

# ── Источники DEX цен для авто-торговли ───────────────────────────────────────
# gecko и search оказались ненадёжными (замороженные цены) — только мониторинг
TRADEABLE_DEX_SOURCES: set[str] = {"addr", "birdeye", "jupiter"}
MONITOR_ONLY_SOURCES:  set[str] = {"search", "gecko"}  # торговля запрещена
