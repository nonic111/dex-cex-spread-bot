"""
Статистика по токенам: история спредов, алертов, верификаций.
Используется для дневного отчёта и команды /stats.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Optional

from analysis.spread_verifier import VerifiedSpread


@dataclass
class TokenRecord:
    symbol:        str
    spread_count:  int   = 0          # сколько раз спред появлялся
    alert_count:   int   = 0          # сколько раз отправлялся алерт
    verified_count: int  = 0          # сколько верифицировано
    false_count:   int   = 0          # сколько ложных
    max_spread:    float = 0.0
    avg_spread:    float = 0.0
    last_spread:   float = 0.0
    _spread_sum:   float = field(default=0.0, repr=False)


class TokenStats:
    """In-memory статистика за сессию."""

    def __init__(self):
        self._tokens:        dict[str, TokenRecord] = {}
        self._alerts_today:  int   = 0
        self._cycles:        int   = 0
        self._verified_total: int  = 0
        self._false_total:   int   = 0
        self._session_start: float = time.monotonic()
        # Последние 100 verified спредов для анализа
        self._recent_verified: deque[VerifiedSpread] = deque(maxlen=100)

    def record_cycle(self, verified_spreads: list[VerifiedSpread]) -> None:
        """Вызывать каждый цикл."""
        self._cycles += 1
        for vs in verified_spreads:
            rec = self._tokens.setdefault(
                vs.symbol, TokenRecord(symbol=vs.symbol)
            )
            rec.spread_count += 1
            rec._spread_sum   += vs.spread_pct
            rec.avg_spread    = rec._spread_sum / rec.spread_count
            rec.last_spread   = vs.spread_pct
            if vs.spread_pct > rec.max_spread:
                rec.max_spread = vs.spread_pct

            if vs.status == "verified":
                rec.verified_count += 1
                self._verified_total += 1
                self._recent_verified.append(vs)
            elif vs.status == "false_spread":
                rec.false_count += 1
                self._false_total += 1

    def record_alert(self, symbol: str) -> None:
        self._alerts_today += 1
        rec = self._tokens.setdefault(symbol, TokenRecord(symbol=symbol))
        rec.alert_count += 1

    def get_top_by_spread(self, n: int = 10) -> list[TokenRecord]:
        return sorted(self._tokens.values(), key=lambda r: r.max_spread, reverse=True)[:n]

    def get_summary(self) -> dict:
        uptime_h = (time.monotonic() - self._session_start) / 3600
        return {
            "cycles":          self._cycles,
            "alerts_today":    self._alerts_today,
            "verified_total":  self._verified_total,
            "false_total":     self._false_total,
            "tokens_seen":     len(self._tokens),
            "uptime_hours":    round(uptime_h, 2),
        }

    @property
    def alerts_today(self) -> int:
        return self._alerts_today

    @property
    def cycles(self) -> int:
        return self._cycles
