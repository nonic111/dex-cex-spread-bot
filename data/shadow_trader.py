"""
Shadow (виртуальные) сделки с симуляцией $100 депозита.

Учитывает:
- Виртуальный баланс: margin блокируется при открытии, возвращается при закрытии
- Комиссии: taker fee 0.1% от notional (size_usd * leverage)
- Проскальзывание: 0.3% per side
- Funding rate: 0.01% per 8h период
- Дневные лимиты: макс убыток, макс сделок
- Cooldown: 15 мин между сделками на одном токене

Логика направления:
  DEX > CEX (dex_premium) → LONG CEX (покупаем там где дешевле)
  CEX > DEX (cex_premium) → SHORT CEX (продаём там где дороже)

Условия закрытия (в порядке приоритета):
  1. Спред < SHADOW_TAKE_PROFIT_SPREAD_PCT → take_profit
  2. P&L < -SHADOW_STOP_LOSS_PCT → stop_loss
  3. Trailing stop: если P&L > 5%, стоп подтягивается до +2%
  4. Таймаут SHADOW_MAX_DURATION_HOURS → timeout
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone, date
from typing import Optional, TYPE_CHECKING

import config

if TYPE_CHECKING:
    from analysis.spread_verifier import VerifiedSpread

logger = logging.getLogger(__name__)

_TRAILING_ACTIVATE_PCT  = 5.0   # активировать trailing stop когда P&L > 5%
_TRAILING_LOCK_PCT      = 2.0   # trailing stop фиксирует не менее +2%
_MIN_POSITION_AGE_SEC   = 60    # мин. время жизни позиции (кроме stop_loss)


@dataclass
class ShadowPosition:
    id:                 str
    symbol:             str
    direction:          str       # "long" | "short"
    entry_price_raw:    float     # цена CEX до слиппеджа
    entry_price:        float     # цена CEX после слиппеджа (используется для P&L)
    size_usd:           float     # маржа (заблокирована из баланса)
    leverage:           int
    position_size:      float     # = size_usd * leverage (notional)
    entry_fee:          float     # комиссия при открытии ($)
    stop_loss_price:    float
    spread_at_entry:    float
    dex_price_at_entry: float
    opened_at:          float     # time.monotonic()
    opened_ts:          str       # ISO timestamp
    verification:       str       # "verified" | "partially_verified" | ...
    dex_chain:          str
    dex_source:         str       # "addr" | "search" | "jupiter"
    dex_liquidity:      float     # ликвидность пула при входе (для оценки slippage)

    # Обновляются каждый цикл
    current_price:   float = 0.0
    current_spread:  float = 0.0
    pnl_usd:         float = 0.0   # P&L от движения цены (gross, без exit costs)
    pnl_pct:         float = 0.0   # % от маржи
    _max_pnl_pct:    float = 0.0
    _trailing_active: bool = False

    # Устанавливаются при закрытии
    net_pnl_usd:     float = 0.0
    gross_pnl_usd:   float = 0.0
    _close_reason:   str   = ""   # причина закрытия (для статистики)

    def update_pnl(self, cex_price: float, current_spread: float) -> None:
        if cex_price <= 0:
            return
        self.current_price  = cex_price
        self.current_spread = current_spread
        if self.direction == "long":
            raw = (cex_price - self.entry_price) / self.entry_price
        else:
            raw = (self.entry_price - cex_price) / self.entry_price
        self.pnl_pct = round(raw * self.leverage * 100, 2)
        self.pnl_usd = round(raw * self.leverage * self.size_usd, 4)

        if self.pnl_pct > self._max_pnl_pct:
            self._max_pnl_pct = self.pnl_pct
        if self._max_pnl_pct >= _TRAILING_ACTIVATE_PCT:
            self._trailing_active = True

    def should_close(self) -> Optional[str]:
        """Проверить условия закрытия. Возвращает reason или None."""
        age_sec = time.monotonic() - self.opened_at

        # Stop-loss проверяется первым, независимо от возраста позиции
        if self.pnl_pct <= -config.SHADOW_STOP_LOSS_PCT:
            return "stop_loss"

        # Остальные условия — только после минимального времени жизни (БАГ 3)
        if age_sec < _MIN_POSITION_AGE_SEC:
            return None

        # Take-profit: спред сузился (current_spread > 0 чтобы не сработать на uninitialized 0.0)
        if self.current_spread > 0 and self.current_spread < config.SHADOW_TAKE_PROFIT_SPREAD_PCT:
            if self.pnl_pct > 0:
                return "take_profit"           # спред закрылся в нашу сторону (БАГ 1)
            else:
                return "spread_converged_loss" # спред закрылся, но цена пошла против

        if self._trailing_active and self.pnl_pct < _TRAILING_LOCK_PCT:
            return "trailing_stop"

        elapsed_h = age_sec / 3600
        if elapsed_h >= config.SHADOW_MAX_DURATION_HOURS:
            return "timeout"

        return None


class ShadowTrader:
    """Управляет виртуальными позициями с учётом баланса, комиссий и слиппеджа."""

    def __init__(self, send_fn=None):
        """
        send_fn: async callable(text: str) — для отправки уведомлений в Telegram.
        """
        self._send  = send_fn
        self._lock  = asyncio.Lock()

        # Виртуальный баланс
        self.balance:         float = config.SHADOW_BALANCE_USD
        self.initial_balance: float = config.SHADOW_BALANCE_USD
        self._start_time:     float = time.time()

        self.open_positions:   list[ShadowPosition] = []
        self.closed_positions: list[ShadowPosition] = []

        # Дневные лимиты
        self.daily_loss:      float         = 0.0
        self.daily_trades:    int           = 0
        self._last_reset_day: Optional[date] = None

        # Cooldown между сделками на одном токене
        self.last_trade_time: dict[str, float] = {}

        # Авто-блоклист при серии убытков
        self.consecutive_losses: dict[str, int] = {}
        self.loss_blacklist: set[str] = set()

        # Накопленная статистика
        self.total_gross_pnl: float = 0.0
        self.total_fees:      float = 0.0
        self.total_slippage:  float = 0.0
        self.total_funding:   float = 0.0

        # Просадка
        self._peak_balance:    float = self.balance
        self.max_drawdown_usd: float = 0.0

        self._ensure_log_dir()

    # ──────────────────────────────────────────
    # Вспомогательные методы
    # ──────────────────────────────────────────

    @staticmethod
    def _calc_slip(size_usd: float, leverage: int, dex_liq: float) -> float:
        """
        Реалистичный slippage per side = базовый + ценовой импакт + половина bid-ask.

        - base:       SHADOW_SLIPPAGE_PCT / 100
        - impact:     notional / dex_liq * SHADOW_SLIPPAGE_IMPACT / 100  (price impact)
        - bid_ask:    SHADOW_BID_ASK_SPREAD_PCT / 2 / 100                 (half spread)

        Если dex_liq = 0 (Jupiter/неизвестно) — используется только base + bid_ask.
        """
        base     = config.SHADOW_SLIPPAGE_PCT / 100
        bid_ask  = config.SHADOW_BID_ASK_SPREAD_PCT / 2 / 100
        if dex_liq > 0:
            notional = size_usd * leverage
            impact   = notional / dex_liq * config.SHADOW_SLIPPAGE_IMPACT / 100
            return max(base, impact) + bid_ask
        return base + bid_ask

    @staticmethod
    def _calc_funding(pos: "ShadowPosition", elapsed_h: float) -> float:
        """
        Динамический funding rate.

        Реальный funding зависит от рыночного сентимента. Используем max_pnl позиции
        как прокси: если тренд шёл за нами → популярная сторона → выше funding.
        Если шёл против → возможно получаем funding (противоположная сторона платит).
        """
        num_periods = int(elapsed_h / 8)
        if num_periods == 0:
            return 0.0
        base = config.SHADOW_FUNDING_RATE_8H_PCT
        if pos._max_pnl_pct >= 5.0:
            # Тренд в нашу сторону → много игроков на этой стороне → платим больше
            rate = base * 2.5
        elif pos._max_pnl_pct <= -3.0:
            # Тренд против нас → противоположная сторона платит нам
            rate = base * 0.2
        else:
            rate = base
        return round(pos.position_size * rate / 100 * num_periods, 6)

    # ──────────────────────────────────────────
    # Проверка условий
    # ──────────────────────────────────────────

    def can_open(self, symbol: str | None = None) -> tuple[bool, str]:
        """Проверить все условия перед открытием. Возвращает (можно, причина)."""
        self._reset_daily_if_needed()

        if len(self.open_positions) >= config.SHADOW_MAX_POSITIONS:
            return False, f"макс позиций ({config.SHADOW_MAX_POSITIONS})"
        if self.daily_trades >= config.SHADOW_DAILY_MAX_TRADES:
            return False, f"макс сделок/день ({config.SHADOW_DAILY_MAX_TRADES})"
        if self.daily_loss >= config.SHADOW_DAILY_LOSS_LIMIT_USD:
            return False, f"дневной лимит потерь (${config.SHADOW_DAILY_LOSS_LIMIT_USD})"
        min_required = (config.SHADOW_AUTO_SIZE_MIN_USD
                        if config.SHADOW_AUTO_SIZE_MODE == "pct_balance"
                        else config.SHADOW_AUTO_SIZE_USD)
        if self.balance < min_required:
            return False, f"мало баланса (${self.balance:.2f})"
        if symbol and not self.can_trade_symbol(symbol):
            remaining = int(config.SHADOW_TRADE_COOLDOWN_SEC - (time.time() - self.last_trade_time.get(symbol, 0)))
            return False, f"cooldown {remaining}с"
        return True, "ok"

    def can_trade_symbol(self, symbol: str) -> bool:
        """Проверить cooldown для конкретного токена."""
        last = self.last_trade_time.get(symbol, 0)
        return time.time() - last >= config.SHADOW_TRADE_COOLDOWN_SEC

    def _reset_daily_if_needed(self) -> None:
        today = datetime.now(timezone.utc).date()
        if self._last_reset_day != today:
            self.daily_loss   = 0.0
            self.daily_trades = 0
            self._last_reset_day = today

    def _adaptive_size_usd(self) -> float:
        """
        Размер позиции на основе последних 5 сделок:
        ≤1 победы из 5 → 50% от базового (защита от серии убытков)
        ≥4 победы из 5 → 150% от базового (усилить выигрышную серию)
        Иначе → базовый размер.
        Ограничено [SHADOW_AUTO_SIZE_MIN_USD, SHADOW_AUTO_SIZE_MAX_USD].
        """
        recent = list(self.closed_positions[-5:])
        if len(recent) < 5:
            base = config.SHADOW_AUTO_SIZE_USD
        else:
            wins = sum(1 for p in recent if p.net_pnl_usd > 0)
            if wins <= 1:
                base = config.SHADOW_AUTO_SIZE_USD * 0.5
            elif wins >= 4:
                base = config.SHADOW_AUTO_SIZE_USD * 1.5
            else:
                base = config.SHADOW_AUTO_SIZE_USD
        return max(config.SHADOW_AUTO_SIZE_MIN_USD,
                   min(config.SHADOW_AUTO_SIZE_MAX_USD, round(base, 2)))

    # ──────────────────────────────────────────
    # Публичный API
    # ──────────────────────────────────────────

    async def open_position(
        self,
        vs: "VerifiedSpread",
        size_usd: float | None = None,
        leverage: int | None   = None,
    ) -> Optional[ShadowPosition]:
        """Открыть виртуальную позицию по верифицированному спреду."""
        leverage = leverage or config.SHADOW_AUTO_LEVERAGE

        # Guard: не открывать если спред ниже минимума (защита от стале алертов)
        min_spread = config.SHADOW_MIN_SPREAD_AUTO_PCT
        if vs.status == "partially_verified":
            min_spread = max(min_spread, config.SHADOW_MIN_SPREAD_PARTIAL_PCT)
        if vs.spread_pct < min_spread:
            logger.warning(
                "[Shadow] %s спред %.1f%% < мин %.1f%% — не открываем",
                vs.symbol, vs.spread_pct, min_spread,
            )
            return None

        # Динамический size: адаптивный (по истории сделок) или % от баланса
        if size_usd is None:
            if config.SHADOW_AUTO_SIZE_MODE == "pct_balance":
                pct_size = round(self.balance * config.SHADOW_AUTO_SIZE_PCT / 100, 2)
                size_usd = max(config.SHADOW_AUTO_SIZE_MIN_USD,
                               min(config.SHADOW_AUTO_SIZE_MAX_USD, pct_size))
            else:
                size_usd = self._adaptive_size_usd()

        async with self._lock:
            # Проверка уже открытой позиции на этом токене
            if any(p.symbol == vs.symbol for p in self.open_positions):
                logger.info("[Shadow] Позиция %s уже открыта", vs.symbol)
                return None

            can, reason = self.can_open(vs.symbol)
            if not can:
                logger.info("[Shadow] Нельзя открыть %s: %s", vs.symbol, reason)
                return None

            cex_price = vs.best_cex_price
            if not cex_price or cex_price <= 0:
                return None

            direction = "long" if vs.direction == "dex_premium" else "short"

            # Динамический slippage: base + ценовой импакт + half bid-ask
            dex_liq   = getattr(vs, "dex_liquidity", 0.0) or 0.0
            slip      = self._calc_slip(size_usd, leverage, dex_liq)
            if direction == "long":
                entry_price = cex_price * (1 + slip)   # лонг: платим дороже
            else:
                entry_price = cex_price * (1 - slip)   # шорт: продаём дешевле

            position_size = size_usd * leverage
            entry_fee     = round(position_size * config.SHADOW_TAKER_FEE_PCT / 100, 6)

            # Stop-loss price — цена при которой PnL = -SHADOW_STOP_LOSS_PCT% маржи
            # Учитываем плечо: движение цены = STOP_LOSS_PCT / leverage
            if direction == "long":
                stop_loss = cex_price * (1 - config.SHADOW_STOP_LOSS_PCT / 100 / leverage)
            else:
                stop_loss = cex_price * (1 + config.SHADOW_STOP_LOSS_PCT / 100 / leverage)

            # Заблокировать маржу из баланса
            self.balance = round(self.balance - size_usd, 4)
            self.daily_trades += 1

            pos = ShadowPosition(
                id                 = f"sh_{uuid.uuid4().hex[:8]}",
                symbol             = vs.symbol,
                direction          = direction,
                entry_price_raw    = cex_price,
                entry_price        = round(entry_price, 8),
                size_usd           = size_usd,
                leverage           = leverage,
                position_size      = position_size,
                entry_fee          = entry_fee,
                stop_loss_price    = round(stop_loss, 8),
                spread_at_entry    = vs.spread_pct,
                dex_price_at_entry = vs.dex_price,
                opened_at          = time.monotonic(),
                opened_ts          = vs.timestamp,
                verification       = vs.status,
                dex_chain          = getattr(vs, "dex_chain", "") or "",
                dex_source         = getattr(vs, "dex_method", "addr") or "addr",
                dex_liquidity      = dex_liq,
            )
            self.open_positions.append(pos)

        self._log_open(pos)
        logger.info(
            "[Shadow] ОТКРЫТА %s: %s @ $%.4g (raw $%.4g) margin=$%g lev=%dx "
            "spread=%.1f%% fee=$%.4f | баланс=$%.2f",
            pos.id, pos.symbol, pos.entry_price, pos.entry_price_raw,
            pos.size_usd, pos.leverage, pos.spread_at_entry, pos.entry_fee,
            self.balance,
        )
        if self._send:
            await self._send(self._fmt_open(pos))
        return pos

    async def check_positions(
        self,
        current_spreads: list["VerifiedSpread"],
        cex_prices: dict[str, float],
    ) -> None:
        """Вызывать каждый цикл: обновить P&L, закрыть по условиям."""
        if not self.open_positions:
            return

        spread_map = {vs.symbol: vs for vs in current_spreads}
        to_close: list[tuple[ShadowPosition, str]] = []

        async with self._lock:
            for pos in list(self.open_positions):
                vs = spread_map.get(pos.symbol)
                current_spread = vs.spread_pct if vs else pos.current_spread

                if vs and vs.best_cex_price:
                    cex_now = vs.best_cex_price
                else:
                    cex_now = cex_prices.get(pos.symbol, pos.current_price)

                pos.update_pnl(cex_now, current_spread)
                reason = pos.should_close()
                if reason:
                    to_close.append((pos, reason))

        for pos, reason in to_close:
            await self._close(pos, reason)

    async def cleanup_blacklisted(self, blacklist: set[str]) -> None:
        """Закрыть все открытые позиции на токенах из блоклиста (БАГ 4)."""
        to_close = [p for p in list(self.open_positions) if p.symbol in blacklist]
        for pos in to_close:
            logger.info("[Shadow] Закрываем позицию %s — токен в блоклисте", pos.symbol)
            # Используем последнюю известную цену; P&L зафиксируется по текущему состоянию
            await self._close(pos, "blacklisted")

    def force_remove_symbols(self, symbols: set[str]) -> None:
        """Принудительно удалить позиции из памяти без расчёта P&L (для startup-очистки)."""
        to_remove = [p for p in list(self.open_positions) if p.symbol in symbols]
        for pos in to_remove:
            self.open_positions.remove(pos)
            self.balance = round(self.balance + pos.size_usd, 4)
            logger.warning(
                "[Shadow] Принудительно удалена позиция %s (startup blacklist purge), "
                "маржа $%.2f возвращена",
                pos.symbol, pos.size_usd,
            )

    async def close_by_symbol(self, symbol: str, reason: str = "manual") -> Optional[ShadowPosition]:
        """Закрыть позицию вручную (из Telegram команды)."""
        async with self._lock:
            pos = next((p for p in self.open_positions if p.symbol == symbol), None)
        if pos:
            await self._close(pos, reason)
        return pos

    def get_open_summary(self) -> str:
        margin_locked = sum(p.size_usd for p in self.open_positions)
        equity        = round(self.balance + margin_locked, 2)
        net_total     = round(equity - self.initial_balance, 2)
        sign          = "+" if net_total >= 0 else ""

        lines = [
            f"💰 Баланс: ${self.balance:.2f} (маржа: ${margin_locked:.2f}) | "
            f"Equity: ${equity:.2f} ({sign}${net_total:.2f})\n"
        ]

        if not self.open_positions:
            lines.append("Нет открытых shadow позиций.")
            return "\n".join(lines)

        lines.append("📝 Открытые позиции:")
        for pos in self.open_positions:
            elapsed_m = int((time.monotonic() - pos.opened_at) / 60)
            pnl_sign  = "+" if pos.pnl_usd >= 0 else ""
            lines.append(
                f"  {pos.symbol} {pos.direction.upper()} "
                f"${pos.size_usd}×{pos.leverage} | "
                f"entry=${pos.entry_price:.4g} "
                f"P&L {pnl_sign}${pos.pnl_usd:.2f} ({pnl_sign}{pos.pnl_pct:.1f}%) "
                f"{elapsed_m}м"
            )
        return "\n".join(lines)

    def get_stats(self) -> dict:
        closed = self.closed_positions
        margin_locked = sum(p.size_usd for p in self.open_positions)
        equity        = round(self.balance + margin_locked, 4)
        total_net_pnl = round(equity - self.initial_balance, 2)

        base = {
            "balance":         round(self.balance, 2),
            "initial_balance": self.initial_balance,
            "equity":          equity,
            "total_net_pnl":   total_net_pnl,
            "margin_locked":   round(margin_locked, 2),
            "max_drawdown":    round(self.max_drawdown_usd, 2),
            "total_gross_pnl": round(self.total_gross_pnl, 2),
            "total_fees":      round(self.total_fees, 4),
            "total_funding":   round(self.total_funding, 4),
            "total_slippage":  round(self.total_slippage, 4),
            "total":           len(closed),
            "open":            len(self.open_positions),
            "wins":            0,
            "losses":          0,
            "timeouts":        0,
            "win_rate":        0.0,
            "avg_win":         0.0,
            "avg_loss":        0.0,
            "best_trade":      "—",
            "worst_trade":     "—",
            "running_hours":   round((time.time() - self._start_time) / 3600, 1),
        }

        if not closed:
            return base

        wins        = [p for p in closed if p.net_pnl_usd > 0]
        losses      = [p for p in closed if p.net_pnl_usd <= 0]
        touts       = [p for p in closed if p._close_reason == "timeout"]
        stop_losses = [p for p in closed if p._close_reason == "stop_loss"]
        take_profits = [p for p in closed if p._close_reason == "take_profit"]

        best  = max(closed, key=lambda p: p.net_pnl_usd)
        worst = min(closed, key=lambda p: p.net_pnl_usd)

        base.update({
            "wins":         len(wins),
            "losses":       len(losses),
            "timeouts":     len(touts),
            "stop_losses":  len(stop_losses),
            "take_profits": len(take_profits),
            "win_rate":     round(len(wins) / len(closed) * 100, 1),
            "avg_win":      round(sum(p.net_pnl_usd for p in wins) / len(wins), 2) if wins else 0,
            "avg_loss":     round(sum(p.net_pnl_usd for p in losses) / len(losses), 2) if losses else 0,
            "best_trade":   f"{best.symbol} (+${best.net_pnl_usd:.2f})",
            "worst_trade":  f"{worst.symbol} (${worst.net_pnl_usd:.2f})",
        })

        # Per-symbol stats (для финального отчёта)
        by_sym: dict[str, list[ShadowPosition]] = {}
        for p in closed:
            by_sym.setdefault(p.symbol, []).append(p)

        sym_stats = []
        for sym, trades in by_sym.items():
            w = sum(1 for t in trades if t.net_pnl_usd > 0)
            pnl = sum(t.net_pnl_usd for t in trades)
            sym_stats.append({
                "symbol": sym,
                "trades": len(trades),
                "wins":   w,
                "win_rate_pct": round(w / len(trades) * 100, 0),
                "net_pnl": round(pnl, 2),
            })
        sym_stats.sort(key=lambda x: x["net_pnl"], reverse=True)
        base["by_symbol"] = sym_stats[:5]

        return base

    # ──────────────────────────────────────────
    # Внутренние методы
    # ──────────────────────────────────────────

    async def _close(self, pos: ShadowPosition, reason: str) -> None:
        """Закрыть позицию: рассчитать net P&L с учётом всех расходов."""
        async with self._lock:
            if pos not in self.open_positions:
                return
            self.open_positions.remove(pos)

        elapsed_h = (time.monotonic() - pos.opened_at) / 3600
        duration_m = int(elapsed_h * 60)

        # Сохраняем причину закрытия для статистики
        pos._close_reason = reason

        # Динамический slippage при выходе (те же условия ликвидности что при входе)
        slip           = self._calc_slip(pos.size_usd, pos.leverage, pos.dex_liquidity)
        exit_price_raw = pos.current_price or pos.entry_price_raw

        # При стоп-лоссе принудительно ограничиваем PnL уровнем -SHADOW_STOP_LOSS_PCT%.
        # Проблема: за 15-секундный цикл цена может прыгнуть далеко за стоп.
        # Решение: рассчитываем forced exit_price_raw = цена при которой gross PnL = -STOP_LOSS_PCT%,
        # и применяем его если текущая цена хуже.
        if reason == "stop_loss":
            max_loss_pct = config.SHADOW_STOP_LOSS_PCT
            if pos.direction == "long":
                # Лонг: убыток когда цена УПАЛА.
                # Целевой exit_price (post-slip) = entry_price * (1 - max_loss_pct/100/leverage)
                forced_exit = pos.entry_price * (1 - max_loss_pct / 100 / pos.leverage)
                forced_raw  = forced_exit / (1 - slip)   # обратный пересчёт до слиппеджа
                exit_price_raw = max(exit_price_raw, forced_raw)   # лонг: выбираем бо́льшую цену
            else:
                # Шорт: убыток когда цена ВЫРОСЛА.
                forced_exit = pos.entry_price * (1 + max_loss_pct / 100 / pos.leverage)
                forced_raw  = forced_exit / (1 + slip)
                exit_price_raw = min(exit_price_raw, forced_raw)   # шорт: выбираем меньшую цену

        if pos.direction == "long":
            exit_price = exit_price_raw * (1 - slip)   # продаём дешевле
        else:
            exit_price = exit_price_raw * (1 + slip)   # покупаем дороже

        # Gross P&L (с учётом slippage обоих сторон через entry_price и exit_price)
        if pos.direction == "long":
            raw_move = (exit_price - pos.entry_price) / pos.entry_price
        else:
            raw_move = (pos.entry_price - exit_price) / pos.entry_price
        gross_pnl = round(raw_move * pos.leverage * pos.size_usd, 4)

        # Расходы
        exit_fee      = round(pos.position_size * config.SHADOW_TAKER_FEE_PCT / 100, 6)
        funding_cost  = self._calc_funding(pos, elapsed_h)
        # Слиппедж уже учтён в ценах; для статистики считаем entry + exit
        slippage_cost = round(pos.position_size * slip * 2, 4)

        net_pnl     = round(gross_pnl - pos.entry_fee - exit_fee - funding_cost, 4)
        net_pnl_pct = round(net_pnl / pos.size_usd * 100, 2)

        # Сохранить в позиции
        pos.gross_pnl_usd = gross_pnl
        pos.net_pnl_usd   = net_pnl

        # Обновить баланс и статистику
        async with self._lock:
            self.closed_positions.append(pos)
            self.balance = round(self.balance + pos.size_usd + net_pnl, 4)

            # Просадка
            if self.balance > self._peak_balance:
                self._peak_balance = self.balance
            else:
                dd = self._peak_balance - self.balance
                if dd > self.max_drawdown_usd:
                    self.max_drawdown_usd = dd

            # Running totals
            self.total_gross_pnl  = round(self.total_gross_pnl + gross_pnl, 4)
            self.total_fees       = round(self.total_fees + pos.entry_fee + exit_fee, 6)
            self.total_funding    = round(self.total_funding + funding_cost, 6)
            self.total_slippage   = round(self.total_slippage + slippage_cost, 4)

            # Дневной убыток
            if net_pnl < 0:
                self.daily_loss = round(self.daily_loss + abs(net_pnl), 4)

            # Cooldown
            self.last_trade_time[pos.symbol] = time.time()

            # Серия убытков → авто-блоклист
            if net_pnl < 0:
                self.consecutive_losses[pos.symbol] = self.consecutive_losses.get(pos.symbol, 0) + 1
                if self.consecutive_losses[pos.symbol] >= 3:
                    self.loss_blacklist.add(pos.symbol)
                    logger.warning(
                        "[Shadow] %s авто-заблокирован: %d убытков подряд",
                        pos.symbol, self.consecutive_losses[pos.symbol],
                    )
            else:
                self.consecutive_losses[pos.symbol] = 0  # сброс при win

        self._log_close(pos, reason, duration_m, gross_pnl, exit_fee, funding_cost,
                        slippage_cost, net_pnl, net_pnl_pct, exit_price_raw, exit_price)

        logger.info(
            "[Shadow] ЗАКРЫТА %s %s: gross=%+.2f$ fees=%.3f$ net=%+.2f$ (%+.1f%%) "
            "reason=%s %dm | баланс=$%.2f",
            pos.id, pos.symbol, gross_pnl,
            pos.entry_fee + exit_fee + funding_cost,
            net_pnl, net_pnl_pct, reason, duration_m, self.balance,
        )
        if self._send:
            await self._send(self._fmt_close(pos, reason, duration_m, net_pnl, net_pnl_pct,
                                             pos.entry_fee, exit_fee, funding_cost))

    # ──────────────────────────────────────────
    # Логирование
    # ──────────────────────────────────────────

    def _log_open(self, pos: ShadowPosition) -> None:
        record = {
            "action":          "open",
            "id":              pos.id,
            "ts":              pos.opened_ts,
            "symbol":          pos.symbol,
            "type":            pos.direction,
            "entry_price_raw": pos.entry_price_raw,
            "entry_price":     pos.entry_price,
            "dex_price":       pos.dex_price_at_entry,
            "spread_at_entry": pos.spread_at_entry,
            "size_usd":        pos.size_usd,
            "leverage":        pos.leverage,
            "position_size":   pos.position_size,
            "entry_fee":       pos.entry_fee,
            "stop_loss_price": pos.stop_loss_price,
            "balance_after":   self.balance,
            "verification":    pos.verification,
            "dex_chain":       pos.dex_chain,
            "dex_source":      pos.dex_source,
            "dex_liquidity":   pos.dex_liquidity,
        }
        self._write_log(record)

    def _log_close(
        self, pos: ShadowPosition, reason: str, duration_m: int,
        gross_pnl: float, exit_fee: float, funding_cost: float,
        slippage_cost: float, net_pnl: float, net_pnl_pct: float,
        exit_price_raw: float, exit_price: float,
    ) -> None:
        closed = self.closed_positions
        wins = sum(1 for p in closed if p.net_pnl_usd > 0)
        win_rate = round(wins / len(closed) * 100, 1) if closed else 0

        record = {
            "action":          "close",
            "id":              pos.id,
            "ts":              datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "symbol":          pos.symbol,
            "type":            pos.direction,
            "entry_price":     pos.entry_price,
            "entry_price_raw": pos.entry_price_raw,
            "exit_price_raw":  exit_price_raw,
            "exit_price":      round(exit_price, 8),
            "spread_at_entry": pos.spread_at_entry,
            "spread_at_exit":  pos.current_spread,
            "size_usd":        pos.size_usd,
            "leverage":        pos.leverage,
            "position_size":   pos.position_size,
            "gross_pnl":       gross_pnl,
            "entry_fee":       pos.entry_fee,
            "exit_fee":        exit_fee,
            "funding_cost":    funding_cost,
            "slippage_cost":   slippage_cost,
            "net_pnl":         net_pnl,
            "net_pnl_pct":     net_pnl_pct,
            "duration_min":    duration_m,
            "reason":          reason,
            "balance_after":   self.balance,
            "total_trades":    len(closed),
            "win_rate":        win_rate,
        }
        self._write_log(record)

    def _write_log(self, record: dict) -> None:
        try:
            with open(config.SHADOW_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as e:
            logger.warning("[Shadow] Ошибка записи лога: %s", e)

    @staticmethod
    def _ensure_log_dir() -> None:
        os.makedirs("logs", exist_ok=True)

    # ──────────────────────────────────────────
    # Форматирование сообщений
    # ──────────────────────────────────────────

    def _fmt_open(self, pos: ShadowPosition) -> str:
        action = "📈 LONG" if pos.direction == "long" else "📉 SHORT"
        slip   = config.SHADOW_SLIPPAGE_PCT
        margin_locked = sum(p.size_usd for p in self.open_positions)
        return (
            f"📝 <b>Shadow открыта</b> — {pos.symbol}\n"
            f"┌ {action} CEX @ <code>${pos.entry_price:.4g}</code> (raw ${pos.entry_price_raw:.4g})\n"
            f"├ Размер: <code>${pos.size_usd}</code> × {pos.leverage}x = <code>${pos.position_size:.0f}</code>\n"
            f"├ Спред при входе: <code>{pos.spread_at_entry:.1f}%</code> [{pos.verification}]\n"
            f"├ Stop-loss: <code>${pos.stop_loss_price:.4g}</code> | Slippage: {slip}%\n"
            f"├ Комиссия входа: <code>${pos.entry_fee:.4f}</code>\n"
            f"└ Баланс: <code>${self.balance:.2f}</code> (позиции: ${margin_locked:.0f}) | ID: <code>{pos.id}</code>"
        )

    def _fmt_close(
        self, pos: ShadowPosition, reason: str, duration_m: int,
        net_pnl: float, net_pnl_pct: float,
        entry_fee: float, exit_fee: float, funding_cost: float,
    ) -> str:
        sign  = "+" if net_pnl >= 0 else ""
        emoji = "✅" if net_pnl > 0 else "🛑"
        reason_map = {
            "take_profit":           "Take Profit (спред сузился ✅)",
            "spread_converged_loss": "Спред закрылся (цена против)",
            "stop_loss":             "Stop Loss",
            "trailing_stop":         "Trailing Stop",
            "timeout":               "Таймаут (4ч)",
            "manual":                "Ручное закрытие",
            "blacklisted":           "Токен в блоклисте",
        }
        total_costs = round(entry_fee + exit_fee + funding_cost, 4)
        return (
            f"{emoji} <b>Shadow закрыта</b> — {pos.symbol}\n"
            f"┌ Причина: {reason_map.get(reason, reason)}\n"
            f"├ Net P&L: <code>{sign}${net_pnl:.2f}</code> ({sign}{net_pnl_pct:.1f}%)\n"
            f"├ Gross: <code>{'+' if pos.gross_pnl_usd >= 0 else ''}"
            f"${pos.gross_pnl_usd:.2f}</code> | Расходы: <code>-${total_costs:.4f}</code>\n"
            f"├ Вход: <code>${pos.entry_price:.4g}</code> → Выход: <code>${pos.current_price:.4g}</code>\n"
            f"├ Длительность: {duration_m}м\n"
            f"└ Баланс: <code>${self.balance:.2f}</code>"
        )
