"""
Хранит историю DEX цен за последние ~10 минут (40 точек по 15с).
Позволяет проверить: двигается ли цена или замерла (мёртвый пул).
"""
from __future__ import annotations

import time
from collections import deque

import config


class PriceHistory:
    """История DEX цен для обнаружения замерших пулов."""

    _WINDOW_SEC = 300   # 5 минут
    _MAXLEN     = 40    # ~10 минут при 15с интервале

    def __init__(self) -> None:
        self._history: dict[str, deque[tuple[float, float]]] = {}

    def update(self, symbol: str, price: float) -> None:
        if symbol not in self._history:
            self._history[symbol] = deque(maxlen=self._MAXLEN)
        self._history[symbol].append((time.time(), price))

    def is_price_alive(self, symbol: str, window_sec: int | None = None) -> bool:
        """
        True если DEX цена двигалась за последние window_sec секунд.
        Замерший пул (одна и та же цена много циклов) → False.

        window_sec: по умолчанию _WINDOW_SEC (300с = 5 мин).
          Для search-токенов используйте 180 (3 мин) — более строгая проверка.
        """
        h = self._history.get(symbol)
        if not h or len(h) < 3:
            return True   # мало данных — не блокировать

        w      = window_sec if window_sec is not None else self._WINDOW_SEC
        cutoff = time.time() - w
        recent = [p for ts, p in h if ts >= cutoff]
        if len(recent) < 3:
            return True   # мало точек в окне — не блокировать

        unique = {round(p, 10) for p in recent}
        return len(unique) >= config.PRICE_ALIVE_MIN_UNIQUE
