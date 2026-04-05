"""
Записывает результаты каждого цикла в JSONL файл.
Один файл на день: logs/spreads_YYYY-MM-DD.jsonl
"""

import json
import os
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import config

if TYPE_CHECKING:
    from spread_calculator import SpreadResult


class DataCollector:
    """Записывает данные циклов сканирования в JSONL."""

    def __init__(self):
        os.makedirs(config.LOG_DIR, exist_ok=True)

    def _log_path(self) -> str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return os.path.join(config.LOG_DIR, f"spreads_{date_str}.jsonl")

    async def save_cycle(
        self,
        cycle_number: int,
        duration_ms: int,
        spreads: list["SpreadResult"],
        tokens_scanned: int,
        stable_false_tokens: list[str] | None = None,
    ) -> None:
        """
        Сохранить результат одного цикла сканирования.
        Записывает ТОЛЬКО спреды > MIN_SPREAD_LOG_PCT.
        """
        above_log   = [s for s in spreads if s["max_spread_pct"] >= config.MIN_SPREAD_LOG_PCT]
        ok_spreads  = [s for s in above_log if s.get("quality") == "ok"]
        suspicious  = [s for s in spreads if s.get("quality") == "suspicious"]

        # Подсчёт по верификации
        verified_count = sum(
            1 for s in above_log if s.get("verify_status") == "verified"
        )
        false_count = sum(
            1 for s in above_log if s.get("verify_status") == "false_spread"
        )

        top_spreads = []
        for s in ok_spreads[:10]:
            entry: dict = {
                "symbol":      s["symbol"],
                "spread":      s["max_spread_pct"],
                "dex":         s["adjusted_dex_price"],
                "dex_raw":     s["dex_price"],
                "cex":         s["best_cex_price"],
                "direction":   s["direction"],
                "cex_source":  s["best_cex"],
                "bybit":       s["bybit_price"],
                "mexc":        s["mexc_price"],
                "dex_source":  s["dex_source"],
                "dex_chain":   s.get("dex_chain", ""),
                "dex_method":  s.get("dex_method", ""),
                "dex_volume_24h": s.get("dex_volume_24h"),
                "dex_liquidity":  s.get("dex_liquidity"),
                # Фаза 2 — верификация
                "cg":              s.get("cg_price"),
                "verification":    s.get("verify_status", "unverified"),
                "cg_vs_dex_pct":   s.get("cg_vs_dex_pct"),
                "cg_vs_cex_pct":   s.get("cg_vs_cex_pct"),
                "confidence":      s.get("confidence"),
                "stable_false":    s["symbol"] in (stable_false_tokens or []),
            }
            if s.get("cex_multiplier", 1) != 1:
                entry["cex_multiplier"] = s["cex_multiplier"]
            top_spreads.append(entry)

        needs_review = [
            {
                "symbol":   s["symbol"],
                "spread":   s["max_spread_pct"],
                "adj_dex":  s["adjusted_dex_price"],
                "cex":      s["best_cex_price"],
                "mult":     s.get("cex_multiplier", 1),
            }
            for s in suspicious[:5]
        ]

        record = {
            "ts":             datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "cycle":          cycle_number,
            "duration_ms":    duration_ms,
            "tokens_scanned": tokens_scanned,
            "tokens_with_prices": len(spreads),
            "spreads_above_3pct":  len(ok_spreads),
            "spreads_above_5pct":  sum(1 for s in ok_spreads if s["max_spread_pct"] >= 5.0),
            "spreads_above_10pct": sum(
                1 for s in ok_spreads if s["max_spread_pct"] >= 10.0
            ),
            "verified_spreads":    verified_count,
            "false_spreads":       false_count,
            "stable_false_tokens": stable_false_tokens or [],
            "top_spreads":    top_spreads,
            "needs_review":   needs_review,
        }

        path = self._log_path()
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as e:
            print(f"[DataCollector] Ошибка записи: {e}")
