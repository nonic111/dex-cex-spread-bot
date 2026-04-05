"""
Telegram бот на aiogram 3.x.

Запускается как фоновая asyncio задача параллельно со сканером.
Поддерживает:
  - Polling в фоне
  - Отправку алертов из scan loop
  - Кнопки Shadow сделок
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Optional, TYPE_CHECKING

import config

if TYPE_CHECKING:
    from analysis.spread_verifier import VerifiedSpread
    from data.shadow_trader import ShadowTrader, ShadowPosition
    from analysis.token_stats import TokenStats
    from data.report_generator import ReportGenerator

logger = logging.getLogger(__name__)

try:
    from aiogram import Bot, Dispatcher
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode
    from bot.handlers import router
    _AIOGRAM_OK = True
except ImportError:
    _AIOGRAM_OK = False
    logger.warning("[TG] aiogram не установлен. Telegram бот отключён. pip install aiogram")


@dataclass
class BotContext:
    """Разделяемое состояние между scan loop и Telegram handlers."""
    tokens:           list[dict]              = field(default_factory=list)
    current_verified: list["VerifiedSpread"]  = field(default_factory=list)
    dex_found:        int                     = 0
    cex_found:        int                     = 0
    last_cycle_ts:    str                     = "—"
    muted_tokens:     set[str]                = field(default_factory=set)
    # Автоматический блоклист для стабильных ложных спредов
    auto_blacklist:   set[str]                = field(default_factory=set)
    # Chat ID берётся от первого кто нажал /start (или из .env как fallback)
    chat_id:          int                     = 0
    # Cooldown: symbol → last alert monotonic time
    _alert_times:     dict[str, float]        = field(default_factory=dict)

    def is_muted(self, symbol: str) -> bool:
        return symbol in self.muted_tokens

    def is_auto_blacklisted(self, symbol: str) -> bool:
        return symbol in self.auto_blacklist

    def can_alert(self, symbol: str) -> bool:
        last = self._alert_times.get(symbol, 0.0)
        return time.monotonic() - last >= config.ALERT_COOLDOWN_SEC

    def mark_alerted(self, symbol: str) -> None:
        self._alert_times[symbol] = time.monotonic()


class TgBot:
    """
    Фасад над aiogram Bot/Dispatcher.
    Если aiogram не установлен или TG_BOT_TOKEN пустой — работает в silent режиме.
    """

    def __init__(self):
        self._bot:       Optional[object] = None
        self._dp:        Optional[object] = None
        self._enabled    = False
        self.ctx         = BotContext(chat_id=config.TG_CHAT_ID)  # .env как fallback
        self._shadow:    Optional["ShadowTrader"] = None

    def setup(
        self,
        shadow_trader:   "ShadowTrader",
        token_stats:     "TokenStats",
        report_gen:      "ReportGenerator",
        stable_detector: object | None = None,
    ) -> None:
        """
        Инициализировать бота и dispatcher.
        Вызывать один раз после создания всех компонентов.
        """
        if not _AIOGRAM_OK:
            return
        if not config.TG_BOT_TOKEN:
            logger.warning("[TG] TG_BOT_TOKEN не задан — Telegram бот отключён")
            return
        if not self.ctx.chat_id:
            logger.info("[TG] TG_CHAT_ID не задан — напишите /start боту чтобы получать алерты")

        self._bot = Bot(
            token=config.TG_BOT_TOKEN,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        self._dp = Dispatcher()
        self._dp.include_router(router)
        self._enabled = True

        # Данные для dependency injection в handlers
        self._dp["ctx"]              = self.ctx
        self._dp["shadow_trader"]    = shadow_trader
        self._dp["token_stats"]      = token_stats
        self._dp["report_gen"]       = report_gen
        self._dp["stable_detector"]  = stable_detector  # для /unblock
        self._shadow                 = shadow_trader

        logger.info("[TG] Бот инициализирован (chat_id=%d)", self.ctx.chat_id)

    async def start_polling(self) -> None:
        """Запустить polling. Вызывать как asyncio задачу. Автоматически перезапускается при сбое."""
        if not self._enabled:
            return
        logger.info("[TG] Запуск polling...")
        while True:
            try:
                await self._dp.start_polling(
                    self._bot,
                    allowed_updates=["message", "callback_query"],
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("[TG] Polling упал: %s — перезапуск через 10с", e)
                await asyncio.sleep(10)

    async def stop(self) -> None:
        if self._bot and self._enabled:
            await self._bot.session.close()

    # ──────────────────────────────────────────
    # Отправка сообщений из scan loop
    # ──────────────────────────────────────────

    async def send_alert(self, vs: "VerifiedSpread") -> None:
        """Отправить алерт о верифицированном спреде."""
        chat_id = self.ctx.chat_id
        if not self._enabled or not chat_id:
            return
        try:
            from bot.keyboards import alert_keyboard, alert_keyboard_active

            # Проверяем: есть ли уже открытая shadow позиция на этот токен
            open_pos = None
            if self._shadow is not None:
                open_pos = next(
                    (p for p in self._shadow.open_positions if p.symbol == vs.symbol), None
                )

            if open_pos is not None:
                # Позиция уже открыта — показываем P&L вместо кнопок открытия
                text = _format_alert_active(vs, open_pos)
                kb   = alert_keyboard_active(vs.symbol)
            else:
                shadow_info = None
                if self._shadow is not None:
                    shadow_info = (len(self._shadow.open_positions), config.SHADOW_MAX_POSITIONS)
                text = _format_alert(vs, shadow_info=shadow_info)
                kb   = alert_keyboard(vs)

            await self._bot.send_message(
                chat_id, text, reply_markup=kb,
                disable_web_page_preview=True,
            )
        except Exception as e:
            logger.warning("[TG] send_alert error: %s", e)

    async def send_text(self, text: str) -> None:
        """Отправить произвольное сообщение (отчёт, уведомление)."""
        chat_id = self.ctx.chat_id
        if not self._enabled or not chat_id:
            return
        try:
            await self._bot.send_message(chat_id, text, disable_web_page_preview=True)
        except Exception as e:
            logger.warning("[TG] send_text error: %s", e)


# ──────────────────────────────────────────────
# Форматирование алерта
# ──────────────────────────────────────────────

def _cex_trade_url(cex: str, symbol: str) -> str:
    """Корректный URL на торговую пару в зависимости от биржи."""
    if not cex:
        return ""
    if cex.lower() == "mexc":
        return f"https://www.mexc.com/exchange/{symbol}_USDT"
    # Bybit по умолчанию
    return f"https://www.bybit.com/trade/usdt/{symbol}USDT"


def _format_alert(vs: "VerifiedSpread", shadow_info: tuple[int, int] | None = None) -> str:
    from scanners.dex_scanner import dex_screener_url

    emoji = "🔥" if vs.spread_pct >= 20 else "📊"
    dex_src = vs.dex_chain + ("*" if vs.dex_method == "search" else "")
    cg_str  = f"${vs.cg_price:.4g}  ({_cg_verdict(vs)})" if vs.cg_price else "н/д"
    vol_str = f"${vs.dex_volume_24h:,.0f}" if vs.dex_volume_24h else "?"
    liq_str = f"${vs.dex_liquidity:,.0f}" if vs.dex_liquidity else "?"

    direction_str = {
        "dex_premium": "DEX дороже → лонг на CEX (buy where cheap)",
        "cex_premium": "CEX дороже → шорт на CEX (sell where expensive)",
    }.get(vs.direction, vs.direction)

    dex_url = dex_screener_url({"chain": vs.dex_chain, "pair_address": vs.dex_pair_address})
    cex_url = _cex_trade_url(vs.best_cex, vs.symbol)

    # Shadow позиции
    if shadow_info is not None:
        open_n, max_n = shadow_info
        shadow_str = f"Открыто: {open_n}/{max_n}"
        if open_n >= max_n:
            shadow_str += " ⛔ лимит"
    else:
        shadow_str = "—"

    lines = [
        f"{emoji} <b>Спред {vs.spread_pct:.1f}% — {vs.symbol}</b>  {vs.status_emoji} {vs.status}",
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        "",
        "📊 <b>Цены:</b>",
        f"├── DEX ({dex_src}): <code>${vs.adjusted_dex_price:.4g}</code>",
        f"├── CEX ({vs.best_cex or '—'}): <code>${vs.best_cex_price:.4g}</code>",
        f"├── CoinGecko: <code>{cg_str}</code>",
        f"└── Спред: <code>{vs.spread_pct:.2f}%</code>",
        "",
        "📈 <b>Анализ:</b>",
        f"├── {direction_str}",
        f"├── Объём DEX 24ч: {vol_str}",
        f"├── Ликвидность: {liq_str}",
        f"└── Shadow: {shadow_str}",
    ]

    if dex_url or cex_url:
        lines += ["", "📎 <b>Ссылки:</b>"]
        if dex_url:
            lines.append(f"<a href='{dex_url}'>DexScreener</a>")
        if cex_url:
            cex_label = (vs.best_cex or "CEX").upper()
            lines.append(f"<a href='{cex_url}'>{cex_label}</a>")

    return "\n".join(lines)


def _format_alert_active(vs: "VerifiedSpread", pos: "ShadowPosition") -> str:
    """Алерт когда shadow позиция на этот токен уже открыта."""
    import time as _time
    from scanners.dex_scanner import dex_screener_url

    emoji      = "🔥" if vs.spread_pct >= 20 else "📊"
    dex_src    = vs.dex_chain + ("*" if vs.dex_method == "search" else "")
    elapsed_m  = int((_time.monotonic() - pos.opened_at) / 60)
    pnl_sign   = "+" if pos.pnl_usd >= 0 else ""
    pnl_emoji  = "📈" if pos.pnl_usd >= 0 else "📉"

    dex_url = dex_screener_url({"chain": vs.dex_chain, "pair_address": vs.dex_pair_address})
    cex_url = _cex_trade_url(vs.best_cex, vs.symbol)

    lines = [
        f"{emoji} <b>Спред {vs.spread_pct:.1f}% — {vs.symbol}</b>  {vs.status_emoji} {vs.status}",
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        "",
        f"✅ <b>Shadow позиция уже открыта</b>",
        f"├── {pos.direction.upper()} ${pos.size_usd} × {pos.leverage}x  |  {elapsed_m}м назад",
        f"├── Вход: <code>${pos.entry_price_raw:.4g}</code>  →  Текущая: <code>${pos.current_price:.4g}</code>",
        f"└── {pnl_emoji} P&L: <code>{pnl_sign}${pos.pnl_usd:.2f}</code> ({pnl_sign}{pos.pnl_pct:.1f}%)",
        "",
        "📊 <b>Текущий спред:</b>",
        f"├── DEX ({dex_src}): <code>${vs.adjusted_dex_price:.4g}</code>",
        f"├── CEX ({vs.best_cex or '—'}): <code>${vs.best_cex_price:.4g}</code>",
        f"└── Спред: <code>{vs.spread_pct:.2f}%</code>",
    ]

    if dex_url or cex_url:
        lines += ["", "📎 <b>Ссылки:</b>"]
        if dex_url:
            lines.append(f"<a href='{dex_url}'>DexScreener</a>")
        if cex_url:
            cex_label = (vs.best_cex or "CEX").upper()
            lines.append(f"<a href='{cex_url}'>{cex_label}</a>")

    return "\n".join(lines)


def _cg_verdict(vs: "VerifiedSpread") -> str:
    if vs.cg_vs_dex_pct is not None and vs.cg_vs_dex_pct < 3.0:
        return "≈DEX ✅"
    if vs.cg_vs_cex_pct is not None and vs.cg_vs_cex_pct < 3.0:
        return "≈CEX ❌"
    return "между"
