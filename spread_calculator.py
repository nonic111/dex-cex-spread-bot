"""
Сравнивает цены DEX и CEX для каждого токена, рассчитывает спреды.

Обработка ложных спредов:
- cex_multiplier: для "1000PEPE" DEX цена умножается на 1000 перед сравнением
- liquidity filter: уже в dex_scanner (>$10K)
- quality: "ok" | "suspicious" (100-500%) | "data_error" (>500% или sanity fail)
  → только "ok" спреды попадают в основную таблицу
  → "suspicious" логируются отдельно как needs_review

Search sanity:
- Цены из search (менее надёжный источник) проходят дополнительную проверку:
  ratio > config.MAX_SEARCH_SPREAD_RATIO → data_error (скорее всего не тот токен)
"""

from datetime import datetime, timezone
from typing import Optional, TypedDict
import logging

import config

logger = logging.getLogger(__name__)


class SpreadResult(TypedDict):
    symbol: str
    dex_price: float           # сырая цена с DEX (за 1 токен)
    adjusted_dex_price: float  # dex_price * cex_multiplier (для сравнения с CEX)
    cex_multiplier: int        # 1 для обычных, 1000 для "1000PEPE"
    dex_source: str            # "jupiter" | "dexscreener"
    dex_chain: str             # "ethereum" | "arbitrum" | "solana" | ...
    dex_method: str            # "addr" | "search"
    dex_pair_address: str      # адрес пары в DexScreener (для ссылки)
    dex_liquidity: float       # ликвидность пула USD
    dex_volume_24h: float      # объём пула за 24ч USD
    bybit_price: Optional[float]
    mexc_price: Optional[float]
    best_cex_price: Optional[float]
    best_cex: Optional[str]    # "bybit" | "mexc"
    spread_vs_bybit_pct: Optional[float]
    spread_vs_mexc_pct: Optional[float]
    spread_bybit_vs_mexc_pct: Optional[float]
    direction: str             # "dex_premium" | "cex_premium" | "neutral"
    max_spread_pct: float
    quality: str               # "ok" | "suspicious" | "data_error"
    timestamp: str


def _spread_pct(price_a: float, price_b: float) -> float:
    """
    Рассчитать спред: (a - b) / min(a, b) * 100
    Положительный → a дороже b.
    """
    if price_a <= 0 or price_b <= 0:
        return 0.0
    return (price_a - price_b) / min(price_a, price_b) * 100.0


def _classify_quality(
    max_spread: float,
    adjusted_dex: float,
    cex: float,
    from_search: bool = False,
) -> str:
    """
    Определить качество спреда.

    "data_error"  — почти наверняка ошибка данных, пропустить
    "suspicious"  — нужна ручная проверка, логировать отдельно
    "ok"          — нормальный спред для торговли
    """
    # Спред > 500% — ошибка данных (даже 1000x токены после коррекции не должны давать такое)
    if max_spread > config.MAX_VALID_SPREAD_PCT:
        return "data_error"

    # Sanity check: отношение скорректированной DEX цены к CEX цене
    if cex > 0 and adjusted_dex > 0:
        ratio = adjusted_dex / cex

        # Универсальный порог: > 10x или < 0.1x — явная ошибка данных
        if ratio > 10.0 or ratio < 0.1:
            return "data_error"

        # Для search результатов — строже: ищем по символу и можем найти не тот токен.
        # Порог MAX_SEARCH_SPREAD_RATIO (по умолчанию 3.0):
        # ratio > 3x или < 0.33x → вероятно не тот токен → data_error
        if from_search:
            max_ratio = getattr(config, "MAX_SEARCH_SPREAD_RATIO", 3.0)
            if ratio > max_ratio or ratio < (1.0 / max_ratio):
                logger.info(
                    "[search_sanity] ratio=%.2f (порог %.1fx) — data_error",
                    ratio, max_ratio,
                )
                return "data_error"

    # Подозрительный диапазон: 100-500%
    if max_spread > config.SUSPICIOUS_SPREAD_PCT:
        return "suspicious"

    return "ok"


class SpreadCalculator:
    """Рассчитывает спреды DEX vs CEX для списка токенов."""

    def calculate_all(
        self,
        tokens: list[dict],
        dex_prices: dict[str, float],
        bybit_prices: dict[str, float],
        mexc_prices: dict[str, float],
        dex_source: str = "jupiter",
        dex_meta: dict[str, dict] | None = None,
    ) -> list[SpreadResult]:
        """
        Для каждого токена рассчитать все спреды.

        dex_prices:   {symbol: price}  — сырые цены с DEX (за 1 токен)
        bybit_prices: {bybit_symbol: price}  — цены Bybit
        mexc_prices:  {symbol: price}  — цены MEXC (normalized)
        dex_meta:     {symbol: {chain, method, pair_address}} — из DexScanner.last_price_meta

        Возвращает список SpreadResult, отсортированный по max_spread_pct DESC.
        Спреды с quality="data_error" НЕ включаются в результат.
        Спреды с quality="suspicious" включаются, но логируются отдельно.
        """
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        results: list[SpreadResult] = []
        data_errors: list[str] = []
        _meta = dex_meta or {}

        for token in tokens:
            sym = token["symbol"]
            dex_price = dex_prices.get(sym)

            if dex_price is None or dex_price <= 0:
                continue

            # Метаданные источника DEX цены
            meta          = _meta.get(sym, {})
            dex_chain     = meta.get("chain", "")
            dex_method    = meta.get("method", "addr")
            dex_pair_pa   = meta.get("pair_address", "")
            dex_liquidity = meta.get("liq", 0.0)
            dex_vol24h    = meta.get("vol24h", 0.0)
            from_search = (dex_method == "search")

            # Множитель: 1000 для "1000PEPE", 1 для всего остального
            cex_multiplier: int = token.get("cex_multiplier", 1)
            adjusted_dex = dex_price * cex_multiplier

            # Цены CEX
            bybit_sym = token.get("cex", {}).get("bybit", {}).get("symbol", "")
            bybit_price = bybit_prices.get(bybit_sym) if bybit_sym else None
            mexc_price = mexc_prices.get(sym)

            # Нет ни одной CEX цены — пропустить
            if bybit_price is None and mexc_price is None:
                continue

            # Спреды DEX (adjusted) vs CEX
            spread_bybit: Optional[float] = None
            if bybit_price and bybit_price > 0:
                spread_bybit = _spread_pct(adjusted_dex, bybit_price)

            spread_mexc: Optional[float] = None
            if mexc_price and mexc_price > 0:
                spread_mexc = _spread_pct(adjusted_dex, mexc_price)

            # Спред CEX vs CEX
            spread_cex: Optional[float] = None
            if bybit_price and mexc_price and bybit_price > 0 and mexc_price > 0:
                spread_cex = _spread_pct(bybit_price, mexc_price)

            # Максимальный абс. спред
            all_spreads = [
                abs(s) for s in [spread_bybit, spread_mexc] if s is not None
            ]
            max_spread = max(all_spreads) if all_spreads else 0.0

            # Лучшая CEX цена (ближайшая к adjusted DEX → минимальный абс. спред)
            best_cex_price: Optional[float] = None
            best_cex: Optional[str] = None
            candidates = []
            if bybit_price:
                candidates.append(("bybit", bybit_price))
            if mexc_price:
                candidates.append(("mexc", mexc_price))
            if candidates:
                best_cex, best_cex_price = min(
                    candidates,
                    key=lambda x: abs(_spread_pct(adjusted_dex, x[1])),
                )

            # Качество данных
            ref_cex = best_cex_price or 0.0
            quality = _classify_quality(max_spread, adjusted_dex, ref_cex,
                                        from_search=from_search)

            if quality == "data_error":
                data_errors.append(
                    f"{sym}: adj_dex={adjusted_dex:.6g} cex={ref_cex:.6g} "
                    f"spread={max_spread:.0f}% mult={cex_multiplier}x "
                    f"src={dex_method}:{dex_chain}"
                )
                continue

            if quality == "suspicious":
                logger.warning(
                    "[needs_review] %s: adj_dex=%.6g cex=%.6g spread=%.1f%% "
                    "mult=%dx src=%s:%s",
                    sym, adjusted_dex, ref_cex, max_spread, cex_multiplier,
                    dex_method, dex_chain,
                )

            # Направление спреда
            direction = "neutral"
            if best_cex_price:
                best_spread_val = _spread_pct(adjusted_dex, best_cex_price)
                if best_spread_val > 1.0:
                    direction = "dex_premium"
                elif best_spread_val < -1.0:
                    direction = "cex_premium"

            results.append(SpreadResult(
                symbol=sym,
                dex_price=dex_price,
                adjusted_dex_price=round(adjusted_dex, 10),
                cex_multiplier=cex_multiplier,
                dex_source=dex_source,
                dex_chain=dex_chain,
                dex_method=dex_method,
                dex_pair_address=dex_pair_pa,
                dex_liquidity=dex_liquidity,
                dex_volume_24h=dex_vol24h,
                bybit_price=bybit_price,
                mexc_price=mexc_price,
                best_cex_price=best_cex_price,
                best_cex=best_cex,
                spread_vs_bybit_pct=round(spread_bybit, 4) if spread_bybit is not None else None,
                spread_vs_mexc_pct=round(spread_mexc, 4) if spread_mexc is not None else None,
                spread_bybit_vs_mexc_pct=round(spread_cex, 4) if spread_cex is not None else None,
                direction=direction,
                max_spread_pct=round(max_spread, 4),
                quality=quality,
                timestamp=now,
            ))

        if data_errors:
            logger.info("[data_error] Пропущено %d токенов:\n  %s",
                        len(data_errors), "\n  ".join(data_errors))

        results.sort(key=lambda r: r["max_spread_pct"], reverse=True)
        return results
