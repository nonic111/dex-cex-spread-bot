"""
Подтверждение спреда: спред должен держаться SPREAD_CONFIRM_CYCLES циклов подряд
выше минимального порога прежде чем автоторговля откроет сделку.
Мгновенные выбросы (1 цикл) отфильтровываются.
"""
from __future__ import annotations

import time

import config


class SpreadConfirmer:
    """Спред подтверждён только если держался N циклов подряд выше порога."""

    _RESET_AFTER_SEC = 300   # сбросить счётчик если спред пропал >5 мин

    def __init__(self) -> None:
        # {symbol: {"first_seen": float, "count": int}}
        self._pending: dict[str, dict] = {}

    def confirm(
        self,
        symbol: str,
        spread_pct: float,
        min_spread: float,
        required_cycles: int | None = None,
    ) -> bool:
        """
        Вернуть True если спред подтверждён (N циклов подряд >= min_spread).
        При первом появлении возвращает False и начинает отсчёт.
        Если спред пропадал дольше _RESET_AFTER_SEC — счётчик сбрасывается.

        required_cycles: переопределить config.SPREAD_CONFIRM_CYCLES для этого вызова.
          Используйте config.SPREAD_CONFIRM_CYCLES_SEARCH (=3) для search-токенов,
          config.SPREAD_CONFIRM_CYCLES (=2) для addr/gecko.
        """
        cycles = required_cycles if required_cycles is not None else config.SPREAD_CONFIRM_CYCLES
        now    = time.time()

        if spread_pct < min_spread:
            # Спред упал ниже порога — сбросить
            self._pending.pop(symbol, None)
            return False

        entry = self._pending.get(symbol)

        if entry is None:
            self._pending[symbol] = {"first_seen": now, "count": 1}
            return False

        # Слишком давно не видели — сброс
        if now - entry["first_seen"] > self._RESET_AFTER_SEC:
            self._pending[symbol] = {"first_seen": now, "count": 1}
            return False

        entry["count"] += 1

        if entry["count"] >= cycles:
            # Подтверждён — убрать из pending (следующий цикл снова начнёт отсчёт)
            del self._pending[symbol]
            return True

        return False

    def reset(self, symbol: str) -> None:
        """Явный сброс (например, после открытия сделки)."""
        self._pending.pop(symbol, None)
