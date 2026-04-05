"""
Тройная верификация спредов: DEX vs CEX vs CoinGecko.

Логика:
  CG ≈ DEX (разница < CONFIRM_THRESHOLD%) → CG подтверждает DEX → verified (реальный спред)
  CG ≈ CEX (разница < CONFIRM_THRESHOLD%) → CG подтверждает CEX → false_spread (DEX врёт)
  CG между DEX и CEX                      → partially_verified
  CG далеко от обоих (>30%)              → data_error
  CG цены нет                             → unverified
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

from spread_calculator import SpreadResult
import config

logger = logging.getLogger(__name__)


@dataclass
class VerifiedSpread:
    """SpreadResult + результат верификации через CoinGecko."""

    # ── Из SpreadResult ──────────────────────────────────────────
    symbol:            str
    dex_price:         float
    adjusted_dex_price: float
    cex_multiplier:    int
    dex_source:        str
    dex_chain:         str
    dex_method:        str
    dex_pair_address:  str
    dex_liquidity:     float
    dex_volume_24h:    float
    bybit_price:       Optional[float]
    mexc_price:        Optional[float]
    best_cex_price:    float
    best_cex:          str
    spread_pct:        float        # = max_spread_pct из SpreadResult
    direction:         str
    quality:           str
    timestamp:         str

    # ── Верификация ──────────────────────────────────────────────
    cg_price:          Optional[float] = None
    # "verified" | "partially_verified" | "false_spread" | "unverified" | "data_error"
    status:            str = "unverified"
    confidence:        str = "low"     # "high" | "medium" | "low"
    cg_vs_dex_pct:     Optional[float] = None
    cg_vs_cex_pct:     Optional[float] = None

    @property
    def is_actionable(self) -> bool:
        """Стоит ли показывать алерт (verified или partially_verified)."""
        return self.status in ("verified", "partially_verified")

    @property
    def status_emoji(self) -> str:
        return {
            "verified":           "✅",
            "partially_verified": "🟡",
            "false_spread":       "❌",
            "unverified":         "⬜",
            "data_error":         "🔴",
        }.get(self.status, "⬜")


def _pct_diff(a: float, b: float) -> float:
    """Относительное отклонение a от b в %."""
    if b <= 0:
        return 999.0
    return abs(a - b) / b * 100.0


class SpreadVerifier:
    """Верифицирует список спредов через CoinGecko цены."""

    def verify_all(
        self,
        spreads: list[SpreadResult],
        cg_prices: dict[str, float],
    ) -> list[VerifiedSpread]:
        """
        Конвертирует SpreadResult → VerifiedSpread для каждого спреда.
        Верификация применяется только для спредов > COINGECKO_VERIFY_THRESHOLD_PCT.
        """
        result = []
        for sr in spreads:
            cg_price = cg_prices.get(sr["symbol"])
            vs = self._verify_one(sr, cg_price)
            result.append(vs)
        return result

    def _verify_one(
        self, sr: SpreadResult, cg_price: Optional[float]
    ) -> VerifiedSpread:
        vs = VerifiedSpread(
            symbol            = sr["symbol"],
            dex_price         = sr["dex_price"],
            adjusted_dex_price= sr["adjusted_dex_price"],
            cex_multiplier    = sr["cex_multiplier"],
            dex_source        = sr["dex_source"],
            dex_chain         = sr.get("dex_chain", ""),
            dex_method        = sr.get("dex_method", "addr"),
            dex_pair_address  = sr.get("dex_pair_address", ""),
            dex_liquidity     = sr.get("dex_liquidity", 0.0),
            dex_volume_24h    = sr.get("dex_volume_24h", 0.0),
            bybit_price       = sr["bybit_price"],
            mexc_price        = sr["mexc_price"],
            best_cex_price    = sr["best_cex_price"] or 0.0,
            best_cex          = sr["best_cex"] or "",
            spread_pct        = sr["max_spread_pct"],
            direction         = sr["direction"],
            quality           = sr["quality"],
            timestamp         = sr["timestamp"],
            cg_price          = cg_price,
        )

        # Не верифицировать маленькие спреды — экономим CG запросы
        if vs.spread_pct < config.COINGECKO_VERIFY_THRESHOLD_PCT:
            vs.status     = "unverified"
            vs.confidence = "low"
            return vs

        if not cg_price or cg_price <= 0:
            vs.status     = "unverified"
            vs.confidence = "low"
            return vs

        dex = vs.adjusted_dex_price
        cex = vs.best_cex_price

        if dex <= 0 or cex <= 0:
            vs.status = "unverified"
            return vs

        cg_vs_dex = _pct_diff(cg_price, dex)
        cg_vs_cex = _pct_diff(cg_price, cex)
        vs.cg_vs_dex_pct = round(cg_vs_dex, 2)
        vs.cg_vs_cex_pct = round(cg_vs_cex, 2)

        threshold = config.COINGECKO_CONFIRM_THRESHOLD  # обычно 3%

        # CG далеко от обоих → ошибка данных
        if cg_vs_dex > 30.0 and cg_vs_cex > 30.0:
            vs.status     = "data_error"
            vs.confidence = "low"
            logger.info(
                "[Verif] %s data_error: CG=%.4g DEX=%.4g CEX=%.4g",
                vs.symbol, cg_price, dex, cex,
            )
            return vs

        cg_confirms_dex = cg_vs_dex <= threshold
        cg_confirms_cex = cg_vs_cex <= threshold

        if cg_confirms_dex and not cg_confirms_cex:
            # CG ≈ DEX → CEX отстаёт → РЕАЛЬНЫЙ спред
            vs.status     = "verified"
            vs.confidence = "high" if cg_vs_dex < 1.5 else "medium"
            logger.info(
                "[Verif] %s VERIFIED: spread=%.1f%% CG≈DEX (Δ%.1f%%) CG_vs_CEX=%.1f%%",
                vs.symbol, vs.spread_pct, cg_vs_dex, cg_vs_cex,
            )

        elif cg_confirms_cex and not cg_confirms_dex:
            # CG ≈ CEX → DEX врёт → ЛОЖНЫЙ спред
            vs.status     = "false_spread"
            vs.confidence = "high" if cg_vs_cex < 1.5 else "medium"
            logger.info(
                "[Verif] %s FALSE_SPREAD: spread=%.1f%% CG≈CEX (Δ%.1f%%) CG_vs_DEX=%.1f%%",
                vs.symbol, vs.spread_pct, cg_vs_cex, cg_vs_dex,
            )

        elif cg_confirms_dex and cg_confirms_cex:
            # Оба близко к CG — но спред всё равно значительный?
            # Маловероятно при threshold=3%, но на всякий случай
            vs.status     = "partially_verified"
            vs.confidence = "medium"

        else:
            # CG между DEX и CEX (или где-то рядом) → частичное подтверждение
            # Определяем: CG ближе к DEX или к CEX?
            if cg_vs_dex < cg_vs_cex:
                vs.status     = "verified" if cg_vs_dex < 10.0 else "partially_verified"
                vs.confidence = "medium" if cg_vs_dex < 5.0 else "low"
            else:
                vs.status     = "false_spread" if cg_vs_cex < 10.0 else "partially_verified"
                vs.confidence = "medium" if cg_vs_cex < 5.0 else "low"

        return vs
