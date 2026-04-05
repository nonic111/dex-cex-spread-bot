"""
Детектор пампов/дампов на DEX.

Отслеживает историю цен DEX и обнаруживает аномальные изменения.
Даёт ранний сигнал: если DEX резко вырос → спред расширится → возможность.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

# Минимальный % изменения для сигнала
_RULES: list[tuple[int, float, str]] = [
    (1,  10.0, "flash"),    # 1 мин: >10% → flash pump/dump
    (5,  15.0, "pump"),     # 5 мин: >15% → pump/dump
    (10, 20.0, "strong"),   # 10 мин: >20% → strong pump/dump
]

_MAX_HISTORY = 80  # точек (~20 минут при цикле 15с)


@dataclass
class PumpSignal:
    symbol:       str
    type:         str    # "pump" | "dump" | "flash_pump" | "flash_dump" | "strong_pump" | "strong_dump"
    change_pct:   float
    timeframe_min: int
    price_now:    float
    price_then:   float
    detected_at:  float  # time.monotonic()


class PumpDetector:
    """Детектор пампов на основе истории цен DEX."""

    def __init__(self, cycle_interval_sec: float = 15.0):
        self._history: dict[str, deque[tuple[float, float]]] = {}
        # symbol → deque[(monotonic_ts, price)]
        self._interval = cycle_interval_sec
        self._last_signals: dict[str, float] = {}  # symbol → ts последнего сигнала
        self._signal_cooldown = 300.0  # 5 мин между повторными сигналами по одному токену

    def update(self, symbol: str, price: float) -> None:
        """Добавить новую точку цены. Вызывать каждый цикл."""
        if symbol not in self._history:
            self._history[symbol] = deque(maxlen=_MAX_HISTORY)
        self._history[symbol].append((time.monotonic(), price))

    def update_all(self, prices: dict[str, float]) -> None:
        """Обновить все токены из словаря {symbol: price}."""
        for sym, price in prices.items():
            if price > 0:
                self.update(sym, price)

    def detect(self, symbol: str) -> Optional[PumpSignal]:
        """
        Проверить наличие пампа/дампа для токена.
        Возвращает None если сигналов нет или cooldown не прошёл.
        """
        hist = self._history.get(symbol)
        if not hist or len(hist) < 5:
            return None

        # Cooldown
        last = self._last_signals.get(symbol, 0.0)
        if time.monotonic() - last < self._signal_cooldown:
            return None

        price_now = hist[-1][1]
        ts_now    = hist[-1][0]
        if price_now <= 0:
            return None

        best_signal: Optional[PumpSignal] = None
        best_change = 0.0

        for timeframe_min, threshold_pct, label in _RULES:
            lookback_sec = timeframe_min * 60
            # Найти точку ~lookback_sec назад
            price_then = None
            for ts, price in reversed(hist):
                if ts_now - ts >= lookback_sec:
                    price_then = price
                    break

            if price_then is None or price_then <= 0:
                continue

            change_pct = (price_now - price_then) / price_then * 100.0
            abs_change = abs(change_pct)

            if abs_change >= threshold_pct and abs_change > best_change:
                best_change = abs_change
                direction   = "pump" if change_pct > 0 else "dump"
                sig_type    = f"{label}_{direction}" if label != "pump" else direction
                best_signal = PumpSignal(
                    symbol        = symbol,
                    type          = sig_type,
                    change_pct    = round(change_pct, 2),
                    timeframe_min = timeframe_min,
                    price_now     = price_now,
                    price_then    = price_then,
                    detected_at   = time.monotonic(),
                )

        if best_signal:
            self._last_signals[symbol] = time.monotonic()
            logger.info(
                "[Pump] %s: %s %.1f%% за %dm (%.4g→%.4g)",
                symbol, best_signal.type, best_signal.change_pct,
                best_signal.timeframe_min, best_signal.price_then, best_signal.price_now,
            )

        return best_signal

    def detect_all(self, symbols: list[str]) -> list[PumpSignal]:
        """Проверить все токены, вернуть список сигналов."""
        signals = []
        for sym in symbols:
            sig = self.detect(sym)
            if sig:
                signals.append(sig)
        return signals
