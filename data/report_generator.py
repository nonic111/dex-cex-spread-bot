"""
Генератор отчётов.
- Дневной отчёт в DAILY_REPORT_HOUR UTC
- Shadow отчёт каждые SHADOW_REPORT_INTERVAL_HOURS
- Финальный 48ч отчёт
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import config

if TYPE_CHECKING:
    from data.shadow_trader import ShadowTrader
    from analysis.token_stats import TokenStats

logger = logging.getLogger(__name__)


class ReportGenerator:
    def __init__(self, shadow_trader: "ShadowTrader", token_stats: "TokenStats"):
        self._shadow = shadow_trader
        self._stats  = token_stats
        self._last_report_day    = -1
        self._last_shadow_report = time.time()   # для 6ч интервала
        self._period_start_equity: float | None = None  # equity в начале периода
        self._final_report_sent  = False          # финальный 48ч отчёт

    async def run_scheduler(self, send_fn) -> None:
        """Фоновая задача: дневной отчёт + shadow отчёт каждые 6ч + финальный 48ч."""
        while True:
            try:
                now = datetime.now(timezone.utc)

                # Дневной отчёт
                if now.hour == config.DAILY_REPORT_HOUR and now.day != self._last_report_day:
                    self._last_report_day = now.day
                    report = self.generate_daily()
                    await send_fn(report)
                    logger.info("[Report] Дневной отчёт отправлен")

                # Shadow периодический отчёт каждые N часов
                interval_sec = config.SHADOW_REPORT_INTERVAL_HOURS * 3600
                if time.time() - self._last_shadow_report >= interval_sec:
                    self._last_shadow_report = time.time()
                    report = self.generate_periodic()
                    await send_fn(report)
                    logger.info("[Report] Периодический shadow отчёт отправлен")

                # Финальный 48ч отчёт
                if (not self._final_report_sent and
                        time.time() - self._shadow._start_time >= config.SHADOW_TEST_DURATION_HOURS * 3600):
                    self._final_report_sent = True
                    report = self.generate_final()
                    await send_fn(report)
                    logger.info("[Report] Финальный 48ч отчёт отправлен")

            except Exception as e:
                logger.warning("[Report] Ошибка scheduler: %s", e)
            await asyncio.sleep(60)

    # ──────────────────────────────────────────────────
    # Дневной отчёт
    # ──────────────────────────────────────────────────

    def generate_daily(self) -> str:
        now   = datetime.now(timezone.utc)
        date  = now.strftime("%d.%m.%Y")
        summ  = self._stats.get_summary()
        sh    = self._shadow.get_stats()
        top   = self._stats.get_top_by_spread(n=5)

        uptime_h = int(summ["uptime_hours"])
        uptime_m = int((summ["uptime_hours"] - uptime_h) * 60)

        # Shadow баланс
        net_pnl  = sh["total_net_pnl"]
        sign     = "+" if net_pnl >= 0 else ""
        net_pct  = round(net_pnl / sh["initial_balance"] * 100, 1)

        if sh["total"] > 0:
            shadow_lines = (
                f"├ Баланс: <code>${sh['equity']:.2f}</code> ({sign}${net_pnl:.2f}, {sign}{net_pct}%)\n"
                f"├ Сделок: {sh['total']} (открыто: {sh['open']})\n"
                f"├ Win rate: {sh['win_rate']}%\n"
                f"└ Net P&L: <code>{sign}${net_pnl:.2f}</code>"
            )
        else:
            shadow_lines = (
                f"├ Баланс: <code>${sh['equity']:.2f}</code>\n"
                f"└ Нет закрытых сделок"
            )

        # Топ токены
        if top:
            top_lines = "\n".join(
                f"  {i+1}. {r.symbol:<10} max={r.max_spread:.1f}% "
                f"alerts={r.alert_count} verified={r.verified_count}"
                for i, r in enumerate(top)
            )
        else:
            top_lines = "  (нет данных)"

        return (
            f"📊 <b>Дневной отчёт — {date}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"📡 <b>Мониторинг:</b>\n"
            f"├ Аптайм: {uptime_h}ч {uptime_m}м\n"
            f"├ Циклов: {summ['cycles']:,}\n"
            f"├ Токенов замечено: {summ['tokens_seen']}\n"
            f"├ Алертов: {summ['alerts_today']}\n"
            f"├ Верифицировано: {summ['verified_total']} ✅\n"
            f"└ Ложных: {summ['false_total']} ❌\n\n"
            f"💰 <b>Shadow депозит:</b>\n"
            f"{shadow_lines}\n\n"
            f"🏆 <b>Топ токены (по макс. спреду):</b>\n"
            f"{top_lines}"
        )

    # ──────────────────────────────────────────────────
    # Периодический отчёт (каждые 6ч)
    # ──────────────────────────────────────────────────

    def generate_periodic(self) -> str:
        sh = self._shadow.get_stats()

        equity      = sh["equity"]
        initial     = sh["initial_balance"]
        net_pnl     = sh["total_net_pnl"]
        net_sign    = "+" if net_pnl >= 0 else ""
        net_pct     = round(net_pnl / initial * 100, 1) if initial else 0
        hours_run   = sh["running_hours"]

        # Период с последнего отчёта
        if self._period_start_equity is None:
            period_pnl = net_pnl
        else:
            period_pnl = round(equity - self._period_start_equity, 2)
        period_sign = "+" if period_pnl >= 0 else ""
        self._period_start_equity = equity

        # Открытые позиции
        open_lines = []
        for p in self._shadow.open_positions:
            psign = "+" if p.pnl_usd >= 0 else ""
            open_lines.append(
                f"├── {p.symbol} {p.direction.upper()} ${p.size_usd} "
                f"| P&L: {psign}${p.pnl_usd:.2f}"
            )

        open_block = "\n".join(open_lines) if open_lines else "└ Нет открытых позиций"

        # Статистика по расходам
        costs_block = (
            f"├── Gross P&L: {'+' if sh['total_gross_pnl'] >= 0 else ''}${sh['total_gross_pnl']:.2f}\n"
            f"├── Комиссии: -${sh['total_fees']:.3f}\n"
            f"├── Фандинг: -${sh['total_funding']:.4f}\n"
            f"├── Слиппедж: -${sh['total_slippage']:.3f}\n"
            f"└── NET: {net_sign}${net_pnl:.2f}"
        )

        interval = config.SHADOW_REPORT_INTERVAL_HOURS
        return (
            f"📊 <b>Shadow отчёт — {hours_run:.0f}ч работы</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"💰 <b>Баланс:</b>\n"
            f"├ Equity: <code>${equity:.2f}</code> ({net_sign}${net_pnl:.2f}, {net_sign}{net_pct}%)\n"
            f"└ За {interval}ч: {period_sign}${period_pnl:.2f}\n\n"
            f"📝 <b>Всего сделок: {sh['total']}</b>\n"
            f"├ ✅ Прибыльных: {sh['wins']}\n"
            f"├ ❌ Убыточных: {sh['losses']}\n"
            f"└ Win rate: {sh['win_rate']}%\n\n"
            f"💵 <b>P&L (накопленный):</b>\n"
            f"{costs_block}\n\n"
            f"📈 <b>Открыто ({len(self._shadow.open_positions)}):</b>\n"
            f"{open_block}\n\n"
            f"📉 Макс просадка: <code>${sh['max_drawdown']:.2f}</code>"
        )

    # ──────────────────────────────────────────────────
    # Финальный 48ч отчёт
    # ──────────────────────────────────────────────────

    def generate_final(self) -> str:
        sh      = self._shadow.get_stats()
        equity  = sh["equity"]
        initial = sh["initial_balance"]
        net_pnl = sh["total_net_pnl"]
        net_sign = "+" if net_pnl >= 0 else ""
        net_pct  = round(net_pnl / initial * 100, 1) if initial else 0
        hours   = sh["running_hours"]

        # Рекомендация
        win_rate = sh["win_rate"]
        if net_pnl > 0 and win_rate >= 50 and sh["max_drawdown"] < initial * 0.15:
            rec = "✅ <b>ПЕРЕХОДИМ к LIVE MICRO</b> ($3 на сделку)\nWin rate и P&L в допустимом диапазоне."
        elif 40 <= win_rate < 50 or abs(net_pnl) < 2:
            rec = "⚠️ <b>ПОВТОРЯЕМ тест</b>\nWin rate пограничный, нужно больше данных."
        else:
            rec = "❌ <b>ПЕРЕСМАТРИВАЕМ стратегию</b>\nWin rate или P&L ниже минимума."

        # Топ-3 символа
        sym_lines = []
        for i, s in enumerate(sh.get("by_symbol", [])[:3], 1):
            psign = "+" if s["net_pnl"] >= 0 else ""
            sym_lines.append(
                f"{i}. {s['symbol']} — {s['trades']} сделок, "
                f"{s['win_rate_pct']:.0f}% win, {psign}${s['net_pnl']:.2f}"
            )
        top_block = "\n".join(sym_lines) if sym_lines else "  (нет данных)"

        # Проекция на $240
        if initial > 0 and net_pnl != 0:
            scale      = 240 / initial
            proj_pnl   = round(net_pnl * scale, 2)
            proj_sign  = "+" if proj_pnl >= 0 else ""
            days_x5    = round(240 / (abs(net_pnl) * scale / (hours / 24)), 0) if net_pnl > 0 else "∞"
            proj_block = (
                f"📊 <b>Если бы с $240 депозитом:</b>\n"
                f"├ Размер сделки: ${240 * 0.05:.0f} (5%)\n"
                f"├ Профит за {hours:.0f}ч: {proj_sign}${proj_pnl:.2f}\n"
                f"└ Путь до $1000: ~{days_x5} дней\n\n"
            )
        else:
            proj_block = ""

        return (
            f"🏁 <b>ФИНАЛЬНЫЙ SHADOW ОТЧЁТ — {hours:.0f} часов</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"💰 <b>Итоговый баланс:</b> <code>${equity:.2f}</code>\n"
            f"📈 Профит: {net_sign}${net_pnl:.2f} ({net_sign}{net_pct}%)\n"
            f"📊 Стартовый депозит: ${initial:.2f}\n\n"
            f"📝 <b>Все сделки: {sh['total']}</b>\n"
            f"├ ✅ Прибыльных: {sh['wins']} ({sh['win_rate']}%)\n"
            f"└ ❌ Убыточных: {sh['losses']}\n\n"
            f"💵 <b>Разбивка P&L:</b>\n"
            f"├ Gross P&L: {'+' if sh['total_gross_pnl'] >= 0 else ''}${sh['total_gross_pnl']:.2f}\n"
            f"├ Комиссии: -${sh['total_fees']:.3f}\n"
            f"├ Фандинг: -${sh['total_funding']:.4f}\n"
            f"├ Слиппедж: -${sh['total_slippage']:.3f}\n"
            f"└ NET: {net_sign}${net_pnl:.2f}\n\n"
            f"📈 Сред. прибыль: +${sh['avg_win']:.2f}\n"
            f"📉 Сред. убыток: ${sh['avg_loss']:.2f}\n"
            f"🔄 Макс просадка: ${sh['max_drawdown']:.2f} "
            f"({round(sh['max_drawdown'] / initial * 100, 1)}%)\n\n"
            f"🏆 <b>Топ-3 токена:</b>\n{top_block}\n\n"
            f"{proj_block}"
            f"{rec}"
        )
