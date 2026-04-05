"""
DEX↔CEX Спред-бот — Фаза 2: Верификация + Telegram + Shadow сделки.

Запуск:
  python main.py                    # непрерывный мониторинг
  python main.py --once             # один цикл и выход
  python main.py --interval 10      # интервал 10 сек
  python main.py --build-tokens     # пересобрать tokens.json и выйти
  python main.py --once --debug     # один цикл + детальная диагностика
  python main.py --dashboard        # + live дашборд на localhost:8080
"""

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from typing import Optional

import aiohttp

import config
from scanners import DexScanner, BybitScanner, MexcScanner
from scanners.dex_scanner import dex_source_label, dex_screener_url
from scanners.coingecko_verifier import CoinGeckoVerifier
from scanners.jupiter_scanner import JupiterScanner
from scanners.birdeye_scanner import BirdeyeScanner, check_birdeye_available
from scanners.geckoterminal_scanner import GeckoTerminalScanner
from spread_calculator import SpreadCalculator, SpreadResult
from data_collector import DataCollector
from analysis import (SpreadVerifier, VerifiedSpread, PumpDetector, TokenStats,
                      StableSpreadDetector, PriceHistory, SpreadConfirmer)
from data import ShadowTrader, ReportGenerator
from bot.tg_bot import TgBot, BotContext

# ──────────────────────────────────────────────
# Логирование
# ──────────────────────────────────────────────

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("scanners.dex_scanner").setLevel(logging.INFO)
logging.getLogger("scanners.coingecko_verifier").setLevel(logging.INFO)
logging.getLogger("analysis.spread_verifier").setLevel(logging.INFO)
logging.getLogger("data.shadow_trader").setLevel(logging.INFO)
logger = logging.getLogger("main")
logger.setLevel(logging.INFO)   # чтобы [Auto] логи были видны

_SPREAD_LINK_THRESHOLD = 20.0


# ──────────────────────────────────────────────
# Консольный вывод
# ──────────────────────────────────────────────

def _bybit_url(bybit_symbol: str) -> str:
    return f"https://www.bybit.com/trade/usdt/{bybit_symbol}"


def print_table(
    cycle: int,
    duration_ms: int,
    verified: list[VerifiedSpread],
    total_tokens: int,
    dex_count: int,
    cex_count: int,
    tokens: list[dict] | None = None,
    stable_false_set: set[str] | None = None,
    do_search: bool = True,
    cg_count: int = 0,
) -> None:
    """Вывод топ-10 спредов + статистика покрытия + ссылки для крупных спредов."""
    now   = datetime.now(timezone.utc).strftime("%H:%M:%S")
    pairs = len(verified)
    search_tag = "" if do_search else " [search:cache]"

    # Предупреждения о пустых данных
    warn = ""
    if dex_count == 0:
        warn += " ⚠️DEX=0!"
    if cg_count == 0:
        warn += " ⚠️CG=0!"

    print(
        f"\n[{now}] Цикл #{cycle} | {total_tokens} токенов | "
        f"DEX: {dex_count} | CEX: {cex_count} | CG: {cg_count} | Пар: {pairs} | "
        f"{duration_ms/1000:.2f}с{search_tag}{warn}"
    )

    sf_set = stable_false_set or set()
    top = [vs for vs in verified if vs.spread_pct >= 1.0][:10]
    if not top:
        print("  Нет значимых спредов (>1%)")
        _print_footer(verified, sf_set)
        return

    # Колонки: Токен | DEX | CEX | CG | Спред | Статус | DEXsrc
    col_widths = [10, 10, 10, 10, 12, 8, 6]
    headers    = ["Токен", "DEX", "CEX", "CG", "Спред", "Статус", "src"]

    sep   = "├" + "┼".join("─" * (w + 2) for w in col_widths) + "┤"
    line  = lambda cells: "│" + "│".join(f" {c:<{w}} " for c, w in zip(cells, col_widths)) + "│"
    top_b = "┌" + "┬".join("─" * (w + 2) for w in col_widths) + "┐"
    bot_b = "└" + "┴".join("─" * (w + 2) for w in col_widths) + "┘"

    print(top_b)
    print(line(headers))
    print(sep)

    token_map       = {t["symbol"]: t for t in (tokens or [])}
    big_spread_info = []

    for vs in top:
        sym     = vs.symbol[:10]
        dex_str = f"${vs.adjusted_dex_price:.4g}"
        if vs.cex_multiplier > 1:
            dex_str += f"×{vs.cex_multiplier}"
        dex_str = dex_str[:10]
        cex_str = f"${vs.best_cex_price:.4g}"[:10] if vs.best_cex_price else "—"
        cg_str  = f"${vs.cg_price:.4g}"[:10]       if vs.cg_price      else "—"

        spread_val = vs.spread_pct
        is_stable  = vs.symbol in sf_set

        if is_stable:
            spread_str = f"{spread_val:.1f}% ⛔"[:12]
            status_abbr = "⛔ стаб"[:8]
        elif vs.quality == "suspicious":
            spread_str  = f"{spread_val:.1f}% ⚠"[:12]
            status_abbr = {
                "verified":           "✅ verif",
                "partially_verified": "🟡 part",
                "false_spread":       "❌ false",
                "unverified":         "⬜ unver",
                "data_error":         "🔴 err",
            }.get(vs.status, vs.status)[:8]
        else:
            flag = " 🔥" if spread_val >= config.MIN_SPREAD_ALERT_PCT else ""
            spread_str  = f"{spread_val:.1f}%{flag}"[:12]
            status_abbr = {
                "verified":           "✅ verif",
                "partially_verified": "🟡 part",
                "false_spread":       "❌ false",
                "unverified":         "⬜ unver",
                "data_error":         "🔴 err",
            }.get(vs.status, vs.status)[:8]

        meta    = {"chain": vs.dex_chain, "method": vs.dex_method}
        src_str = dex_source_label(meta)[:6]

        print(line([sym, dex_str, cex_str, cg_str, spread_str, status_abbr, src_str]))

        if spread_val >= _SPREAD_LINK_THRESHOLD and not is_stable:
            dex_link = dex_screener_url({"chain": vs.dex_chain, "pair_address": vs.dex_pair_address})
            tok      = token_map.get(vs.symbol)
            bybit_sym = (tok or {}).get("cex", {}).get("bybit", {}).get("symbol", "")
            cex_link  = _bybit_url(bybit_sym) if bybit_sym else None
            vol_s    = f"${vs.dex_volume_24h:,.0f}" if vs.dex_volume_24h else "?"
            liq_s    = f"${vs.dex_liquidity:,.0f}"  if vs.dex_liquidity  else "?"
            big_spread_info.append((vs.symbol, spread_val, dex_link, cex_link, vol_s, liq_s))

    print(bot_b)
    _print_footer(verified, sf_set)

    if big_spread_info:
        print(f"\nСпреды >{_SPREAD_LINK_THRESHOLD:.0f}% — ссылки для проверки:")
        for sym, sp, dl, cl, vol, liq in big_spread_info:
            print(f"  {sym} {sp:.1f}%  vol24h={vol}  liq={liq}")
            if dl:
                print(f"    DEX: {dl}")
            if cl:
                print(f"    CEX: {cl}")


def _print_footer(verified: list[VerifiedSpread], stable_false_set: set[str] | None = None) -> None:
    sf_set = stable_false_set or set()
    # ok — не stable_false
    ok_s   = [vs for vs in verified if vs.quality == "ok" and vs.symbol not in sf_set]
    susp   = [vs for vs in verified if vs.quality == "suspicious"]
    verif  = [vs for vs in verified if vs.status == "verified" and vs.symbol not in sf_set]
    false_ = [vs for vs in verified if vs.status == "false_spread"]
    stab   = [vs for vs in verified if vs.symbol in sf_set]
    a10    = sum(1 for vs in ok_s if vs.spread_pct >= 10)
    a5     = sum(1 for vs in ok_s if vs.spread_pct >= 5)
    a3     = sum(1 for vs in ok_s if vs.spread_pct >= 3)
    parts  = [f"Спредов >10%: {a10} | >5%: {a5} | >3%: {a3}"]
    if stab:
        parts.append(f"⛔ stable_false: {len(stab)}")
    if susp:
        parts.append(f"⚠ needs_review: {len(susp)}")
    if verif:
        parts.append(f"✅ verified: {len(verif)}")
    if false_:
        parts.append(f"❌ false: {len(false_)}")
    print(" | ".join(parts))


def print_debug(
    tokens: list[dict],
    dex_prices: dict[str, float],
    bybit_prices: dict[str, float],
    mexc_prices: dict[str, float],
    cg_prices: dict[str, float],
    dex_scanner: "DexScanner | None" = None,
) -> None:
    print("\n" + "=" * 60)
    print("DEBUG: покрытие цен")
    print("=" * 60)

    no_dex: list[str] = []
    no_cex: list[str] = []

    for t in tokens:
        sym      = t["symbol"]
        bybit_sym = t.get("cex", {}).get("bybit", {}).get("symbol", "")
        has_dex  = sym in dex_prices
        has_bybit = bybit_sym in bybit_prices if bybit_sym else False
        has_mexc = sym in mexc_prices

        if not has_dex:
            no_dex.append(sym)
        if not has_bybit and not has_mexc:
            no_cex.append(sym)

    dex_count = len(dex_prices)
    cex_count = sum(
        1 for t in tokens
        if t.get("cex", {}).get("bybit", {}).get("symbol", "") in bybit_prices
        or t["symbol"] in mexc_prices
    )
    sol_count = sum(1 for t in tokens if t.get("solana_mint") and t["symbol"] in dex_prices)
    eth_count = sum(1 for t in tokens if t.get("ethereum_address") and t["symbol"] in dex_prices)

    print(f"Всего токенов:       {len(tokens)}")
    print(f"С DEX ценой:         {dex_count}  (Solana: {sol_count}, Ethereum: {eth_count})")
    print(f"С CEX ценой (Bybit): {len(bybit_prices)}")
    print(f"С CEX ценой (MEXC):  {len(mexc_prices)}")
    print(f"С обеими ценами:     {cex_count}")
    print(f"CoinGecko цены:      {len(cg_prices)}")
    print(f"Без DEX цены:        {len(no_dex)}")
    print(f"Без CEX цены:        {len(no_cex)}")

    if no_cex:
        print(f"\nБез CEX (первые 10): {', '.join(no_cex[:10])}")

    if dex_scanner is not None:
        print("\n" + dex_scanner.get_miss_report(top_n=20))
    print("=" * 60)


# ──────────────────────────────────────────────
# Загрузка tokens.json
# ──────────────────────────────────────────────

def load_tokens() -> list[dict]:
    if not os.path.exists(config.TOKENS_FILE):
        print(f"[!] {config.TOKENS_FILE} не найден.")
        print("    Запустите: python token_list_builder.py")
        sys.exit(1)

    with open(config.TOKENS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    tokens  = data.get("tokens", [])
    updated = data.get("updated_at", "неизвестно")
    sol_n   = sum(1 for t in tokens if t.get("solana_mint"))
    eth_n   = sum(1 for t in tokens if t.get("ethereum_address"))
    print(f"[+] Загружено {len(tokens)} токенов (обновлено: {updated})")
    print(f"    Solana: {sol_n} | Ethereum: {eth_n}")
    return tokens


# ──────────────────────────────────────────────
# Один цикл сканирования
# ──────────────────────────────────────────────

async def _check_jupiter_available(session: aiohttp.ClientSession) -> bool:
    """Проверить доступность Jupiter Price API. Пробует v2 и lite-api fallback."""
    SOL_MINT = "So11111111111111111111111111111111111111112"
    candidates = [
        ("https://api.jup.ag/price/v2",       {"ids": SOL_MINT}),
        ("https://lite-api.jup.ag/price/v2",  {"ids": SOL_MINT}),
    ]
    for url, params in candidates:
        try:
            async with session.get(url, params=params,
                                   timeout=aiohttp.ClientTimeout(total=6)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if data.get("data"):
                        print(f"[+] Jupiter: найден рабочий endpoint {url}")
                        # Патчим scanner URL если это не дефолтный
                        if "lite-api" in url:
                            from scanners import jupiter_scanner as _jmod
                            _jmod.JupiterScanner.BASE_URL = url
                        return True
                else:
                    logger.debug("[Jupiter] %s → HTTP %d", url, resp.status)
        except Exception as e:
            logger.debug("[Jupiter] %s → %s", url, e)
    return False


def _merge_dex_prices(
    dex_prices:     dict[str, float],
    gecko_result:   dict[str, float],
    sol_result:     dict[str, float],
    dex:            "DexScanner",
    sol_src:        str,
    gecko_terminal: "GeckoTerminalScanner | None" = None,
) -> dict[str, float]:
    """
    Объединить DEX цены с приоритетом: addr > gecko/birdeye/jupiter > search.
    Обновляет dex.last_price_meta для gecko/sol токенов.
    """
    merged = dict(dex_prices)

    for sym, price in gecko_result.items():
        existing = dex.last_price_meta.get(sym, {})
        if existing.get("method") == "addr":
            continue
        merged[sym] = price
        chain = (
            (gecko_terminal.last_chain.get(sym) if gecko_terminal else None)
            or existing.get("chain", "?")
        )
        dex.last_price_meta[sym] = {
            "chain":        chain,
            "method":       "gecko",
            "pair_address": existing.get("pair_address", ""),
            "liq":          existing.get("liq", 0.0),
            "vol24h":       existing.get("vol24h", 0.0),
        }

    for sym, price in sol_result.items():
        if dex.last_price_meta.get(sym, {}).get("method") == "addr":
            continue
        merged[sym] = price
        dex.last_price_meta[sym] = {
            "chain": "solana", "method": sol_src,
            "pair_address": "", "liq": 0.0, "vol24h": 0.0,
        }

    return merged


async def run_scan_cycle(
    tokens:           list[dict],
    dex:              DexScanner,
    bybit:            BybitScanner,
    mexc:             MexcScanner,
    calculator:       SpreadCalculator,
    collector:        DataCollector,
    verifier:         SpreadVerifier,
    cg:               CoinGeckoVerifier,
    pump:             PumpDetector,
    shadow:           ShadowTrader,
    token_stats:      TokenStats,
    tg_bot:           TgBot,
    stable_detector:  "StableSpreadDetector",
    price_history:    "PriceHistory",
    spread_confirmer: "SpreadConfirmer",
    cycle:            int,
    debug:            bool = False,
    do_search:        bool = True,
    jupiter:          "JupiterScanner | None" = None,
    gecko_terminal:   "GeckoTerminalScanner | None" = None,
) -> list[VerifiedSpread]:
    """Выполнить один полный цикл сканирования (Фаза 2)."""
    t_start = time.monotonic()

    # DEX + MEXC + GeckoTerminal + Solana — всё параллельно; Bybit через WS-кэш
    gather_tasks: list = [
        dex.get_prices(tokens, do_search=do_search),   # [0]
        mexc.get_prices(tokens),                        # [1]
    ]
    has_gecko   = (gecko_terminal is not None
                   and config.GECKO_TERMINAL_ENABLED
                   and cycle % config.GECKO_TERMINAL_UPDATE_INTERVAL == 0)
    has_jupiter = jupiter is not None

    if has_gecko:
        gather_tasks.append(gecko_terminal.get_prices(tokens))  # [2]
    if has_jupiter:
        gather_tasks.append(jupiter.get_prices(tokens))         # [2] или [3]

    gather_results = await asyncio.gather(*gather_tasks, return_exceptions=True)

    dex_raw  = gather_results[0]
    mexc_raw = gather_results[1]
    if isinstance(dex_raw, Exception):
        logger.warning("[DEX] %s", dex_raw)
    if isinstance(mexc_raw, Exception):
        logger.warning("[MEXC] %s", mexc_raw)

    dex_prices_raw: dict[str, float] = dex_raw  if not isinstance(dex_raw, Exception)  else {}
    mexc_prices:    dict[str, float] = mexc_raw if not isinstance(mexc_raw, Exception) else {}

    idx = 2
    gecko_result: dict[str, float] = {}
    if has_gecko:
        gr = gather_results[idx]
        gecko_result = gr if not isinstance(gr, Exception) else {}
        if isinstance(gr, Exception):
            logger.warning("[GeckoTerminal] %s", gr)
        idx += 1

    sol_result: dict[str, float] = {}
    sol_src = ""
    if has_jupiter:
        sr = gather_results[idx]
        sol_src    = "birdeye" if isinstance(jupiter, BirdeyeScanner) else "jupiter"
        sol_result = sr if not isinstance(sr, Exception) else {}
        if isinstance(sr, Exception):
            logger.warning("[%s] %s", sol_src, sr)
        elif sol_result:
            logger.info("[%s] Цены для %d Solana токенов", sol_src, len(sol_result))

    # Объединить все DEX источники: addr > gecko/sol > search
    dex_prices = _merge_dex_prices(
        dex_prices_raw, gecko_result, sol_result,
        dex, sol_src, gecko_terminal if has_gecko else None,
    )

    # Обновить историю DEX цен (для обнаружения замерших пулов)
    for sym, price in dex_prices.items():
        price_history.update(sym, price)

    bybit_prices = bybit.get_prices()
    cg_prices    = await cg.get_prices()

    if debug:
        print_debug(tokens, dex_prices, bybit_prices, mexc_prices, cg_prices, dex_scanner=dex)

    # Рассчитать спреды
    spreads = calculator.calculate_all(
        tokens=tokens,
        dex_prices=dex_prices,
        bybit_prices=bybit_prices,
        mexc_prices=mexc_prices,
        dex_meta=dex.last_price_meta,
    )

    # Верифицировать через CoinGecko
    verified = verifier.verify_all(spreads, cg_prices)

    # ── Детектор стабильных ложных спредов ─────────────────────────────────
    for vs in verified:
        stable_detector.update(vs.symbol, vs.spread_pct)

    stable_false_list = stable_detector.get_false_list()
    stable_false_set  = set(stable_false_list)

    # Авто-блоклист: если stable_false >= AUTO_BLACKLIST_AFTER_HOURS
    for sym in stable_false_list:
        if sym not in tg_bot.ctx.auto_blacklist:
            hours = stable_detector.stable_hours(sym)
            if hours >= config.AUTO_BLACKLIST_AFTER_HOURS:
                tg_bot.ctx.auto_blacklist.add(sym)
                logger.warning(
                    "[StableDetector] %s → автоблоклист (%.1fч stable_false)", sym, hours
                )
                await tg_bot.send_text(
                    f"⛔ <b>{sym}</b> добавлен в автоблоклист\n"
                    f"Причина: стабильный ложный спред {hours:.0f}ч\n"
                    f"Разблокировать: /unblock {sym}"
                )

    # БАГ 4: закрыть позиции на токенах из блоклиста (SYMBOL_BLACKLIST + auto_blacklist + loss_blacklist)
    full_blacklist = config.SYMBOL_BLACKLIST | tg_bot.ctx.auto_blacklist | shadow.loss_blacklist
    await shadow.cleanup_blacklisted(full_blacklist)

    # Обновить pump detector
    pump.update_all(dex_prices)
    pump_signals = pump.detect_all([vs.symbol for vs in verified])
    if pump_signals:
        for sig in pump_signals:
            logger.info("[Pump] %s: %s %.1f%% за %dm", sig.symbol, sig.type, sig.change_pct, sig.timeframe_min)

    # Обновить token stats
    token_stats.record_cycle(verified)

    # Обновить BotContext
    tg_bot.ctx.current_verified = verified
    tg_bot.ctx.dex_found        = len(dex_prices)
    tg_bot.ctx.cex_found        = sum(
        1 for t in tokens
        if t.get("cex", {}).get("bybit", {}).get("symbol", "") in bybit_prices
        or t["symbol"] in mexc_prices
    )
    tg_bot.ctx.last_cycle_ts = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")

    # Проверить shadow позиции
    bybit_sym_to_price = {
        t["symbol"]: bybit_prices.get(t.get("cex", {}).get("bybit", {}).get("symbol", ""), 0.0)
        for t in tokens
    }
    await shadow.check_positions(verified, bybit_sym_to_price)

    # Авто-открытие shadow сделок
    if config.SHADOW_AUTO_TRADE:
        for vs in verified:
            min_spread = config.SHADOW_MIN_SPREAD_AUTO_PCT
            if vs.status == "partially_verified":
                min_spread = max(min_spread, config.SHADOW_MIN_SPREAD_PARTIAL_PCT)

            if vs.spread_pct < min_spread:
                continue
            if vs.spread_pct > config.MAX_AUTO_TRADE_SPREAD_PCT:
                logger.info("[Auto] %s %.1f%% → пропуск: слишком большой спред (>%.0f%%)",
                            vs.symbol, vs.spread_pct, config.MAX_AUTO_TRADE_SPREAD_PCT)
                continue
            if vs.symbol in stable_false_set:
                logger.info("[Auto] %s %.1f%% → пропуск: stable_false", vs.symbol, vs.spread_pct)
                continue
            if vs.symbol in config.SYMBOL_BLACKLIST:
                logger.info("[Auto] %s %.1f%% → пропуск: SYMBOL_BLACKLIST", vs.symbol, vs.spread_pct)
                continue
            if tg_bot.ctx.is_auto_blacklisted(vs.symbol):
                logger.info("[Auto] %s %.1f%% → пропуск: auto_blacklist", vs.symbol, vs.spread_pct)
                continue
            if config.SHADOW_ONLY_VERIFIED_AUTO and vs.status not in ("verified", "partially_verified"):
                logger.info("[Auto] %s %.1f%% → пропуск: статус=%s", vs.symbol, vs.spread_pct, vs.status)
                continue
            # CG фильтр: CG≈CEX + DEX далеко → DEX цена ненадёжная
            if vs.cg_vs_cex_pct is not None and vs.cg_vs_dex_pct is not None:
                if vs.cg_vs_cex_pct < 2.0 and vs.cg_vs_dex_pct > 8.0:
                    logger.info("[Auto] %s %.1f%% → пропуск: CG≈CEX (%.1f%%) и далеко от DEX (%.1f%%)",
                                vs.symbol, vs.spread_pct, vs.cg_vs_cex_pct, vs.cg_vs_dex_pct)
                    continue

            # Защита по источнику DEX цены:
            # search/gecko (MONITOR_ONLY) — торговля запрещена (замороженные цены = убытки)
            # addr/birdeye/jupiter (TRADEABLE) — стандартная: 2 цикла
            dex_method = dex.last_price_meta.get(vs.symbol, {}).get("method", "search")

            if dex_method in config.MONITOR_ONLY_SOURCES:
                logger.info("[Auto] %s %.1f%% %s → пропуск: MONITOR_ONLY источник",
                            vs.symbol, vs.spread_pct, dex_method)
                continue
            else:
                # addr / birdeye / jupiter — 2 цикла (стандарт)
                if not spread_confirmer.confirm(vs.symbol, vs.spread_pct, min_spread):
                    cnt = spread_confirmer._pending.get(vs.symbol, {}).get("count", 0)
                    logger.info("[Auto] %s %.1f%% %s → ждём %d циклов (сейчас %d)",
                                vs.symbol, vs.spread_pct, dex_method,
                                config.SPREAD_CONFIRM_CYCLES, cnt)
                    continue

            logger.info("[Auto] %s %.1f%% %s → проверяем can_open()", vs.symbol, vs.spread_pct, vs.status)
            can, reason = shadow.can_open(vs.symbol)
            if not can:
                logger.info("[Auto] %s → пропуск: %s", vs.symbol, reason)
                continue
            logger.info("[Auto] %s → can_open=True → ОТКРЫВАЕМ", vs.symbol)
            pos = await shadow.open_position(
                vs,
                size_usd=config.SHADOW_AUTO_SIZE_USD,
                leverage=config.SHADOW_AUTO_LEVERAGE,
            )
            if pos:
                spread_confirmer.reset(vs.symbol)

    # Алерты для verified/partially_verified спредов
    for vs in verified:
        if vs.spread_pct < config.MIN_SPREAD_ALERT_PCT:
            continue
        if vs.symbol in stable_false_set:
            continue  # стабильный ложный спред — не алертить
        if tg_bot.ctx.is_auto_blacklisted(vs.symbol):
            continue  # в автоблоклисте
        if config.ONLY_VERIFIED_ALERTS and not vs.is_actionable:
            continue
        if tg_bot.ctx.is_muted(vs.symbol):
            continue
        if not tg_bot.ctx.can_alert(vs.symbol):
            continue

        tg_bot.ctx.mark_alerted(vs.symbol)
        token_stats.record_alert(vs.symbol)
        await tg_bot.send_alert(vs)

    duration_ms = int((time.monotonic() - t_start) * 1000)
    print_table(
        cycle, duration_ms, verified,
        len(tokens), len(dex_prices), tg_bot.ctx.cex_found,
        tokens=tokens,
        stable_false_set=stable_false_set,
        do_search=do_search,
        cg_count=len(cg_prices),
    )

    # Сохранить в JSONL (конвертируем VerifiedSpread → dict для совместимости)
    spread_dicts = [_vs_to_dict(vs) for vs in verified]
    await collector.save_cycle(
        cycle_number=cycle,
        duration_ms=duration_ms,
        spreads=spread_dicts,
        tokens_scanned=len(tokens),
        stable_false_tokens=stable_false_list,
    )

    return verified


def _vs_to_dict(vs: VerifiedSpread) -> dict:
    """Конвертировать VerifiedSpread в dict для DataCollector."""
    return {
        "symbol":              vs.symbol,
        "dex_price":           vs.dex_price,
        "adjusted_dex_price":  vs.adjusted_dex_price,
        "cex_multiplier":      vs.cex_multiplier,
        "dex_source":          vs.dex_source,
        "dex_chain":           vs.dex_chain,
        "dex_method":          vs.dex_method,
        "dex_pair_address":    vs.dex_pair_address,
        "dex_liquidity":       vs.dex_liquidity,
        "dex_volume_24h":      vs.dex_volume_24h,
        "bybit_price":         vs.bybit_price,
        "mexc_price":          vs.mexc_price,
        "best_cex_price":      vs.best_cex_price,
        "best_cex":            vs.best_cex,
        "spread_vs_bybit_pct": None,
        "spread_vs_mexc_pct":  None,
        "spread_bybit_vs_mexc_pct": None,
        "direction":           vs.direction,
        "max_spread_pct":      vs.spread_pct,
        "quality":             vs.quality,
        "timestamp":           vs.timestamp,
        # Фаза 2 поля
        "cg_price":            vs.cg_price,
        "verify_status":       vs.status,
        "confidence":          vs.confidence,
        "cg_vs_dex_pct":       vs.cg_vs_dex_pct,
        "cg_vs_cex_pct":       vs.cg_vs_cex_pct,
    }


# ──────────────────────────────────────────────
# Главная функция
# ──────────────────────────────────────────────

async def main(args: argparse.Namespace) -> None:
    if args.build_tokens:
        from token_list_builder import build_token_list
        await build_token_list()
        return

    tokens = load_tokens()
    if not tokens:
        print("[!] tokens.json пустой. Запустите: python token_list_builder.py")
        sys.exit(1)

    # Применить постоянный блоклист (разные токены с одним тикером и т.п.)
    if config.SYMBOL_BLACKLIST:
        blocked = [t["symbol"] for t in tokens if t["symbol"] in config.SYMBOL_BLACKLIST]
        tokens  = [t for t in tokens if t["symbol"] not in config.SYMBOL_BLACKLIST]
        if blocked:
            print(f"[+] Блоклист: удалено {blocked}")

    bybit_futures_symbols = [
        t["cex"]["bybit"]["symbol"]
        for t in tokens
        if t.get("cex", {}).get("bybit", {}).get("has_futures")
    ]
    bybit_spot_symbols = [
        t["cex"]["bybit"]["symbol"]
        for t in tokens
        if t.get("cex", {}).get("bybit", {}).get("has_spot")
        and not t.get("cex", {}).get("bybit", {}).get("has_futures")
    ]
    mexc_symbols = [
        t["cex"]["mexc"]["symbol"]
        for t in tokens if "mexc" in t.get("cex", {})
    ]

    interval = args.interval or config.SCAN_INTERVAL_SEC

    connector = aiohttp.TCPConnector(limit=100, ttl_dns_cache=300, ssl=False)
    async with aiohttp.ClientSession(connector=connector) as session:

        # ── Инициализация сканеров ────────────────────────────
        dex         = DexScanner(session)
        bybit       = BybitScanner(session)
        mexc        = MexcScanner(session)
        cg          = CoinGeckoVerifier(session)

        # ── Solana агрегатор: Birdeye (если ключ есть) → Jupiter → DexScreener ─
        jupiter: JupiterScanner | None = None
        if config.BIRDEYE_API_KEY:
            print("[+] Проверяем Birdeye API...")
            birdeye_ok = await check_birdeye_available(session, config.BIRDEYE_API_KEY)
            if birdeye_ok:
                # Переиспользуем jupiter-слот: BirdeyeScanner совместим по интерфейсу
                jupiter = BirdeyeScanner(session, config.BIRDEYE_API_KEY)  # type: ignore[assignment]
                print("[+] Birdeye доступен — Solana цены через Birdeye")
            else:
                print("[!] Birdeye API ключ не работает (401?) — Solana цены через DexScreener")
        else:
            print("[+] Проверяем Jupiter Price API...")
            jupiter_available = await _check_jupiter_available(session)
            if jupiter_available:
                jupiter = JupiterScanner(session)
                print("[+] Jupiter доступен — будет использован для Solana токенов")
            else:
                print("[!] Jupiter недоступен — Solana цены через DexScreener")
                print("    Совет: добавьте BIRDEYE_API_KEY= в .env для лучших Solana цен")
        calculator  = SpreadCalculator()
        collector   = DataCollector()

        # ── GeckoTerminal — дополнительный DEX источник ──────
        gecko_terminal: GeckoTerminalScanner | None = None
        if config.GECKO_TERMINAL_ENABLED:
            gecko_terminal = GeckoTerminalScanner(session)
            gecko_ok = await gecko_terminal.check_available()
            if gecko_ok:
                print("[+] GeckoTerminal доступен — дополнительный DEX источник")
            else:
                print("[!] GeckoTerminal недоступен — отключён")
                gecko_terminal = None

        # ── Инициализация Фазы 2 ─────────────────────────────
        verifier         = SpreadVerifier()
        pump             = PumpDetector(cycle_interval_sec=interval)
        token_stats      = TokenStats()
        tg_bot           = TgBot()
        stable_detector  = StableSpreadDetector()
        price_history    = PriceHistory()
        spread_confirmer = SpreadConfirmer()

        shadow = ShadowTrader(send_fn=tg_bot.send_text)
        # Принудительно очистить позиции из статического блоклиста при старте
        shadow.force_remove_symbols(config.SYMBOL_BLACKLIST)
        report = ReportGenerator(shadow, token_stats)

        tg_bot.setup(shadow, token_stats, report, stable_detector=stable_detector)
        tg_bot.ctx.tokens = tokens

        # ── CoinGecko маппинг ─────────────────────────────────
        print("[+] Загрузка CoinGecko ID маппинга...")
        await cg.load_id_map(tokens)
        if cg.mapped_count == 0:
            print(f"    [!] Маппинг не загружен — CoinGecko API недоступен (429/401/сеть)")
            print(f"    [!] Верификация спредов будет отключена. Попытки продолжатся в фоне.")
        else:
            print(f"    Сматчено: {cg.mapped_count}/{len(tokens)} токенов")

        # ── Bybit WebSocket ───────────────────────────────────
        mexc.set_target_symbols(mexc_symbols)
        print(
            f"[+] Bybit: futures WS {len(bybit_futures_symbols)} | "
            f"spot REST {len(bybit_spot_symbols)} символов..."
        )
        await bybit.start(bybit_futures_symbols, spot_symbols=bybit_spot_symbols)

        warmup = config.BYBIT_WS_WARMUP_SEC
        print(f"[+] Ждём {warmup}с для заполнения кэша Bybit...")
        await asyncio.sleep(warmup)
        print(f"[+] Bybit кэш: {len(bybit.prices)} тикеров")

        # Первичное заполнение CG цен
        print("[+] Первый запрос CoinGecko цен...")
        await cg.fetch_prices_now()

        print(f"[+] Запуск сканирования. Интервал: {interval}с\n")

        # ── Фоновые задачи ────────────────────────────────────
        bg_tasks: list[asyncio.Task] = []

        if tg_bot._enabled:
            bg_tasks.append(asyncio.create_task(tg_bot.start_polling(), name="tg_polling"))

        bg_tasks.append(asyncio.create_task(
            cg.periodic_update(config.COINGECKO_UPDATE_INTERVAL_SEC), name="cg_update"
        ))
        bg_tasks.append(asyncio.create_task(
            report.run_scheduler(tg_bot.send_text), name="daily_report"
        ))

        if args.dashboard:
            from dashboard.dashboard import Dashboard
            dash = Dashboard(tg_bot.ctx, shadow, token_stats)
            bg_tasks.append(asyncio.create_task(dash.start(), name="dashboard"))
            print(f"[+] Дашборд запущен на http://localhost:{config.DASHBOARD_PORT}")

        # ── Основной цикл ─────────────────────────────────────
        cycle          = 0
        search_counter = 0
        _warmup_launched = False
        try:
            while True:
                cycle          += 1
                search_counter += 1
                # Цикл #1 — только addr-батч (быстро, ~5с).
                # Search запускается в фоне сразу после цикла #1 и заполняет кэш.
                # Начиная с цикла #2 — кэш уже частично заполнен и продолжает пополняться.
                # Плановый search (do_search=True) — раз в SEARCH_EVERY_N_CYCLES, начиная с цикла 41.
                if cycle == 1:
                    do_search = False
                else:
                    do_search = (search_counter % config.SEARCH_EVERY_N_CYCLES == 1)

                try:
                    await run_scan_cycle(
                        tokens, dex, bybit, mexc,
                        calculator, collector, verifier, cg,
                        pump, shadow, token_stats, tg_bot,
                        stable_detector=stable_detector,
                        price_history=price_history,
                        spread_confirmer=spread_confirmer,
                        cycle=cycle,
                        debug=args.debug,
                        do_search=do_search,
                        jupiter=jupiter,
                        gecko_terminal=gecko_terminal,
                    )
                except Exception as e:
                    logger.error("Ошибка в цикле #%d: %s", cycle, e, exc_info=True)

                # После первого цикла — запустить прогрев search кэша в фоне
                if cycle == 1 and not _warmup_launched:
                    _warmup_launched = True
                    asyncio.create_task(
                        dex.warmup_search_cache(tokens), name="search_warmup"
                    )
                    print("[+] Search кэш прогревается в фоне...")

                if args.once:
                    break

                await asyncio.sleep(interval)

        except KeyboardInterrupt:
            print("\n[!] Остановлено пользователем")
        finally:
            for task in bg_tasks:
                task.cancel()
            await bybit.stop()
            await tg_bot.stop()


# ──────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="DEX↔CEX Спред-бот — Фаза 2"
    )
    parser.add_argument("--once",         action="store_true", help="Один цикл и выход")
    parser.add_argument("--interval",     type=int, default=None,
                        help=f"Интервал (сек, по умолчанию {config.SCAN_INTERVAL_SEC})")
    parser.add_argument("--build-tokens", action="store_true", help="Пересобрать tokens.json и выйти")
    parser.add_argument("--debug",        action="store_true", help="Детальная диагностика покрытия цен")
    parser.add_argument("--dashboard",    action="store_true", help=f"Live дашборд на :{config.DASHBOARD_PORT}")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    try:
        asyncio.run(main(args))
    except KeyboardInterrupt:
        pass
