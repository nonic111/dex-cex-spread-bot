"""
Обработчики команд и callback-кнопок Telegram бота (aiogram 3.x).

Доступные команды:
  /start   — приветствие
  /status  — аптайм, статистика сканера
  /top     — топ-10 спредов прямо сейчас
  /shadow  — открытые shadow позиции
  /stats   — статистика shadow сделок
  /report  — дневной отчёт
  /settings — настройки
  /muted   — список замьюченных токенов
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery

from bot.keyboards import alert_keyboard, alert_keyboard_active, positions_keyboard, settings_keyboard, main_menu
import config

if TYPE_CHECKING:
    from bot.tg_bot import BotContext
    from data.shadow_trader import ShadowTrader
    from analysis.token_stats import TokenStats

logger = logging.getLogger(__name__)
router = Router()


# ──────────────────────────────────────────────
# Команды
# ──────────────────────────────────────────────

@router.message(Command("start"))
async def cmd_start(message: Message, ctx: "BotContext", **kw):
    # Запоминаем chat_id того кто нажал /start — на него будут приходить все алерты
    new_id   = message.chat.id
    was_set  = ctx.chat_id != 0 and ctx.chat_id != new_id

    ctx.chat_id = new_id
    logger.info("[TG] chat_id установлен: %d (from /start)", new_id)

    notice = ""
    if was_set:
        notice = "\n\n⚠️ Алерты переключены на этот чат."

    await message.answer(
        f"👋 <b>DEX↔CEX Спред-бот</b>\n\n"
        f"Сканирую DEX и CEX в поисках арбитражных возможностей.\n"
        f"Алерты приходят сюда (chat_id: <code>{new_id}</code>){notice}\n\n"
        "Используйте кнопки меню внизу 👇",
        reply_markup=main_menu(),
    )


@router.message(Command("status"))
async def cmd_status(message: Message, ctx: "BotContext", token_stats: "TokenStats", **kw):
    summ = token_stats.get_summary()
    uptime_h = int(summ["uptime_hours"])
    uptime_m = int((summ["uptime_hours"] - uptime_h) * 60)

    dex_found = getattr(ctx, "dex_found", 0)
    cex_found = getattr(ctx, "cex_found", 0)
    n_tokens  = len(getattr(ctx, "tokens", []))

    await message.answer(
        f"📊 <b>Статус бота</b>\n"
        f"┌ Аптайм: {uptime_h}ч {uptime_m}м\n"
        f"├ Токенов: {n_tokens} (DEX: {dex_found} | CEX: {cex_found})\n"
        f"├ Циклов: {summ['cycles']:,}\n"
        f"├ Алертов сегодня: {summ['alerts_today']}\n"
        f"├ Верифицировано: {summ['verified_total']} ✅\n"
        f"├ Ложных: {summ['false_total']} ❌\n"
        f"└ Последнее обновление: {getattr(ctx, 'last_cycle_ts', '—')}"
    )


@router.message(Command("top"))
async def cmd_top(message: Message, ctx: "BotContext", **kw):
    spreads = getattr(ctx, "current_verified", [])
    if not spreads:
        await message.answer("Нет данных. Подождите следующего цикла сканирования.")
        return

    top = sorted(spreads, key=lambda s: s.spread_pct, reverse=True)[:10]
    lines = ["<b>Топ-10 спредов прямо сейчас:</b>\n"]
    for i, vs in enumerate(top, 1):
        status_e = vs.status_emoji
        src      = vs.dex_chain[:3] + ("*" if vs.dex_method == "search" else "")
        lines.append(
            f"{i}. <b>{vs.symbol}</b> {vs.spread_pct:.1f}% {status_e}\n"
            f"   DEX ${vs.adjusted_dex_price:.4g} | CEX ${vs.best_cex_price:.4g} | src:{src}"
        )
    await message.answer("\n".join(lines))


@router.message(Command("shadow"))
async def cmd_shadow(message: Message, shadow_trader: "ShadowTrader", **kw):
    text = shadow_trader.get_open_summary()
    open_syms = [p.symbol for p in shadow_trader.open_positions]
    if open_syms:
        await message.answer(text, reply_markup=positions_keyboard(open_syms))
    else:
        await message.answer(text)


@router.message(Command("stats"))
async def cmd_stats(message: Message, shadow_trader: "ShadowTrader", **kw):
    st = shadow_trader.get_stats()
    net_sign = "+" if st["total_net_pnl"] >= 0 else ""
    net_pct  = round(st["total_net_pnl"] / st["initial_balance"] * 100, 1) if st["initial_balance"] else 0

    lines = [
        f"💰 <b>Shadow депозит</b>",
        f"┌ Equity: <code>${st['equity']:.2f}</code> ({net_sign}${st['total_net_pnl']:.2f}, {net_sign}{net_pct}%)",
        f"├ Баланс: <code>${st['balance']:.2f}</code> | Маржа: <code>${st['margin_locked']:.2f}</code>",
        f"├ Макс просадка: <code>${st['max_drawdown']:.2f}</code>",
        f"├ Аптайм: {st['running_hours']:.1f}ч",
    ]

    if st["total"] > 0:
        lines += [
            f"│",
            f"├ Сделок: {st['total']} (открыто: {st['open']})",
            f"├ ✅ Прибыльных: {st['wins']} | ❌ Убыточных: {st['losses']}",
            f"├ Win rate: <code>{st['win_rate']}%</code>",
            f"├ Сред. прибыль: <code>+${st['avg_win']:.2f}</code>",
            f"├ Сред. убыток: <code>${st['avg_loss']:.2f}</code>",
            f"│",
            f"├ Gross P&L: <code>{'+' if st['total_gross_pnl'] >= 0 else ''}${st['total_gross_pnl']:.2f}</code>",
            f"├ Комиссии: <code>-${st['total_fees']:.3f}</code>",
            f"├ Слиппедж: <code>-${st['total_slippage']:.3f}</code>",
            f"├ Лучшая: {st['best_trade']}",
            f"└ Худшая: {st['worst_trade']}",
        ]
    else:
        lines.append(f"└ Нет закрытых сделок")

    await message.answer("\n".join(lines))


@router.message(Command("report"))
async def cmd_report(message: Message, report_gen=None, **kw):
    if report_gen is None:
        await message.answer("Генератор отчётов не инициализирован.")
        return
    text = report_gen.generate_daily()
    await message.answer(text)


@router.message(Command("settings"))
async def cmd_settings(message: Message, ctx: "BotContext", **kw):
    muted = sorted(getattr(ctx, "muted_tokens", set()))
    muted_str = ", ".join(muted) if muted else "нет"
    await message.answer(
        f"⚙️ <b>Настройки</b>\n"
        f"┌ Мин. спред для алерта: {config.MIN_SPREAD_ALERT_PCT}%\n"
        f"├ Только verified: {'Да' if config.ONLY_VERIFIED_ALERTS else 'Нет'}\n"
        f"├ CG порог верификации: {config.COINGECKO_VERIFY_THRESHOLD_PCT}%\n"
        f"├ Shadow размер: ${config.SHADOW_DEFAULT_SIZE_USD} × {config.SHADOW_DEFAULT_LEVERAGE}x\n"
        f"├ Stop-loss: {config.SHADOW_STOP_LOSS_PCT}%\n"
        f"├ Take-profit спред: <{config.SHADOW_TAKE_PROFIT_SPREAD_PCT}%\n"
        f"└ Замьючены: {muted_str}",
        reply_markup=settings_keyboard(),
    )


@router.message(Command("muted"))
async def cmd_muted(message: Message, ctx: "BotContext", **kw):
    muted = sorted(getattr(ctx, "muted_tokens", set()))
    if not muted:
        await message.answer("Нет замьюченных токенов.")
    else:
        await message.answer("🔇 Замьюченные: " + ", ".join(muted))


@router.message(Command("blacklist"))
async def cmd_blacklist(message: Message, ctx: "BotContext", **kw):
    bl = sorted(getattr(ctx, "auto_blacklist", set()))
    if not bl:
        await message.answer("Автоблоклист пуст.")
    else:
        await message.answer(
            "⛔ <b>Автоблоклист</b> (стабильные ложные спреды):\n" +
            "\n".join(f"  • {sym}" for sym in bl) +
            "\n\nЧтобы разблокировать: /unblock SYMBOL"
        )


@router.message(Command("unblock"))
async def cmd_unblock(message: Message, ctx: "BotContext", stable_detector=None, **kw):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /unblock SYMBOL\nНапример: /unblock BNB")
        return
    sym = parts[1].strip().upper()
    bl  = getattr(ctx, "auto_blacklist", set())
    if sym not in bl:
        await message.answer(f"{sym} не найден в автоблоклисте.")
        return
    bl.discard(sym)
    ctx.auto_blacklist = bl
    # Сбросить историю детектора чтобы токен мог накопить новую статистику
    if stable_detector is not None:
        stable_detector.remove(sym)
    await message.answer(f"✅ {sym} удалён из автоблоклиста. История сброшена.")


# ──────────────────────────────────────────────
# Обработчики кнопок меню (ReplyKeyboard)
# ──────────────────────────────────────────────

@router.message(F.text == "📊 Статус")
async def btn_status(message: Message, ctx: "BotContext", token_stats: "TokenStats", **kw):
    await cmd_status(message, ctx=ctx, token_stats=token_stats)

@router.message(F.text == "📈 Топ спреды")
async def btn_top(message: Message, ctx: "BotContext", **kw):
    await cmd_top(message, ctx=ctx)

@router.message(F.text == "📝 Позиции")
async def btn_shadow(message: Message, shadow_trader: "ShadowTrader", **kw):
    await cmd_shadow(message, shadow_trader=shadow_trader)

@router.message(F.text == "💰 Статистика")
async def btn_stats(message: Message, shadow_trader: "ShadowTrader", **kw):
    await cmd_stats(message, shadow_trader=shadow_trader)

@router.message(F.text == "📋 Отчёт")
async def btn_report(message: Message, report_gen=None, **kw):
    await cmd_report(message, report_gen=report_gen)

@router.message(F.text == "⛔ Блоклист")
async def btn_blacklist(message: Message, ctx: "BotContext", **kw):
    await cmd_blacklist(message, ctx=ctx)


# ──────────────────────────────────────────────
# Callback обработчики
# ──────────────────────────────────────────────

@router.callback_query(F.data.startswith("shadow:"))
async def cb_shadow(callback: CallbackQuery, shadow_trader: "ShadowTrader", ctx: "BotContext", **kw):
    _, size_str, symbol = callback.data.split(":", 2)
    size = float(size_str)

    # Найти текущий спред
    spreads = getattr(ctx, "current_verified", [])
    vs = next((s for s in spreads if s.symbol == symbol), None)
    if vs is None:
        await callback.answer("Спред устарел — нет данных.", show_alert=True)
        return

    # Проверить что спред всё ещё достаточный (алерт мог прийти давно)
    min_spread = config.SHADOW_MIN_SPREAD_AUTO_PCT
    if vs.status == "partially_verified":
        min_spread = max(min_spread, config.SHADOW_MIN_SPREAD_PARTIAL_PCT)
    if vs.spread_pct < min_spread:
        await callback.answer(
            f"Спред {vs.spread_pct:.1f}% < мин {min_spread:.0f}% — сигнал устарел.",
            show_alert=True,
        )
        return

    pos = await shadow_trader.open_position(vs, size_usd=size)
    if pos:
        await callback.answer(f"✅ Shadow открыта: {symbol} ${size}", show_alert=False)
    else:
        await callback.answer("Не удалось открыть (лимит позиций или уже открыта).", show_alert=True)


@router.callback_query(F.data.startswith("skip:"))
async def cb_skip(callback: CallbackQuery, **kw):
    sym = callback.data.split(":", 1)[1]
    await callback.answer(f"Пропущено: {sym}")


@router.callback_query(F.data.startswith("mute:"))
async def cb_mute(callback: CallbackQuery, ctx: "BotContext", **kw):
    sym = callback.data.split(":", 1)[1]
    muted = getattr(ctx, "muted_tokens", set())
    muted.add(sym)
    ctx.muted_tokens = muted
    await callback.answer(f"🔇 {sym} замьючен")


@router.callback_query(F.data.startswith("details:"))
async def cb_details(callback: CallbackQuery, ctx: "BotContext", **kw):
    sym = callback.data.split(":", 1)[1]
    spreads = getattr(ctx, "current_verified", [])
    vs = next((s for s in spreads if s.symbol == symbol), None) if (symbol := sym) else None
    if vs is None:
        await callback.answer("Данные устарели.", show_alert=True)
        return
    text = _format_details(vs)
    await callback.message.answer(text)
    await callback.answer()


@router.callback_query(F.data.startswith("pos_pnl:"))
async def cb_pos_pnl(callback: CallbackQuery, shadow_trader: "ShadowTrader", **kw):
    """Показать текущий P&L позиции по нажатию кнопки в алерте."""
    sym = callback.data.split(":", 1)[1]
    pos = next((p for p in shadow_trader.open_positions if p.symbol == sym), None)
    if pos is None:
        await callback.answer(f"Позиция {sym} уже закрыта.", show_alert=True)
        return
    import time as _time
    elapsed_m = int((_time.monotonic() - pos.opened_at) / 60)
    pnl_sign  = "+" if pos.pnl_usd >= 0 else ""
    await callback.answer(
        f"{sym} {pos.direction.upper()} {elapsed_m}м\n"
        f"P&L: {pnl_sign}${pos.pnl_usd:.2f} ({pnl_sign}{pos.pnl_pct:.1f}%)\n"
        f"Вход: ${pos.entry_price_raw:.4g} → ${pos.current_price:.4g}",
        show_alert=True,
    )


@router.callback_query(F.data.startswith("close_pos:"))
async def cb_close_pos(callback: CallbackQuery, shadow_trader: "ShadowTrader", **kw):
    sym = callback.data.split(":", 1)[1]
    pos = await shadow_trader.close_by_symbol(sym, reason="manual")
    if pos:
        await callback.answer(f"Позиция {sym} закрыта. P&L: {pos.pnl_usd:+.2f}$")
    else:
        await callback.answer(f"Позиция {sym} не найдена.")


@router.callback_query(F.data == "refresh_positions")
async def cb_refresh_positions(callback: CallbackQuery, shadow_trader: "ShadowTrader", **kw):
    text     = shadow_trader.get_open_summary()
    open_sym = [p.symbol for p in shadow_trader.open_positions]
    await callback.message.edit_text(
        text,
        reply_markup=positions_keyboard(open_sym) if open_sym else None,
    )
    await callback.answer()


@router.callback_query(F.data == "show_muted")
async def cb_show_muted(callback: CallbackQuery, ctx: "BotContext", **kw):
    muted = sorted(getattr(ctx, "muted_tokens", set()))
    text  = "🔇 Замьюченные: " + (", ".join(muted) if muted else "нет")
    await callback.answer(text, show_alert=True)


@router.callback_query(F.data == "clear_muted")
async def cb_clear_muted(callback: CallbackQuery, ctx: "BotContext", **kw):
    ctx.muted_tokens = set()
    await callback.answer("Мут сброшен для всех токенов.", show_alert=True)


# ──────────────────────────────────────────────
# Вспомогательные функции
# ──────────────────────────────────────────────

def _format_details(vs) -> str:
    from scanners.dex_scanner import dex_screener_url
    dex_url = dex_screener_url({
        "chain": vs.dex_chain, "pair_address": vs.dex_pair_address
    }) or "—"
    cex_url = f"https://www.bybit.com/trade/usdt/{vs.best_cex}USDT" if vs.best_cex else "—"
    cg_str  = f"${vs.cg_price:.4g}" if vs.cg_price else "н/д"
    return (
        f"📊 <b>Детали: {vs.symbol}</b>\n"
        f"├ DEX ({vs.dex_chain}): <code>${vs.adjusted_dex_price:.4g}</code>\n"
        f"├ CEX ({vs.best_cex}): <code>${vs.best_cex_price:.4g}</code>\n"
        f"├ CoinGecko: <code>{cg_str}</code>\n"
        f"├ Спред: <code>{vs.spread_pct:.2f}%</code>\n"
        f"├ Статус: {vs.status_emoji} {vs.status}\n"
        f"├ Vol24h: ${vs.dex_volume_24h:,.0f} | Liq: ${vs.dex_liquidity:,.0f}\n"
        f"├ DEX src: {vs.dex_chain}{'*' if vs.dex_method == 'search' else ''}\n"
        f"🔗 <a href='{dex_url}'>DexScreener</a> | "
        f"<a href='{cex_url}'>Bybit</a>"
    )
