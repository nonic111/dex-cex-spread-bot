"""
Детектор стабильных ложных спредов.

Логика: реальный арбитражный спред ДОЛЖЕН сходиться (цены выравниваются).
Если спред стабилен часами и не падает ниже порога — это ложный спред
(DexScreener search нашёл устаревший/неправильный пул).

Критерии ложного стабильного спреда:
  1. >80% наблюдений за последний час имеют spread > threshold
  2. Std dev < 15% от среднего (слишком стабильно — реальный спред бы скакал)

Типичные случаи:
  BNB/OKB/SD — search находит Wrapped версии на Ethereum с устаревшей ценой.
"""

import time
from collections import deque


class StableSpreadDetector:
    """
    Отслеживает историю спредов каждого токена.
    window=240 циклов при 15с = ~1 час.
    """

    def __init__(self, window: int = 240):
        self.window = window
        # symbol → deque of (monotonic_ts, spread_pct)
        self._history: dict[str, deque] = {}
        # symbol → monotonic_ts когда впервые помечен как stable_false
        self._stable_since: dict[str, float] = {}

    def update(self, symbol: str, spread_pct: float) -> None:
        """Добавить текущий спред в историю."""
        if symbol not in self._history:
            self._history[symbol] = deque(maxlen=self.window)
        self._history[symbol].append((time.monotonic(), spread_pct))

    def is_stable_false(
        self,
        symbol: str,
        threshold_pct: float = 3.0,
        min_points: int = 30,
    ) -> bool:
        """
        Спред считается ложным если:
          - накоплено >= min_points наблюдений (~7.5 мин)
          - >80% из них выше threshold_pct
          - std_dev < 15% от среднего (стабильность — признак фейка)

        Реальный спред периодически сходится; ложный — стоит как вкопанный.
        """
        history = self._history.get(symbol)
        if not history or len(history) < min_points:
            return False

        spreads = [sp for _, sp in history]
        above = sum(1 for s in spreads if s > threshold_pct)
        ratio = above / len(spreads)
        if ratio < 0.8:
            # Спред часто опускался ниже порога → не стабильный
            self._stable_since.pop(symbol, None)
            return False

        avg = sum(spreads) / len(spreads)
        if avg <= 0:
            return False

        variance = sum((s - avg) ** 2 for s in spreads) / len(spreads)
        std = variance ** 0.5

        if std >= avg * 0.15:
            # Высокая волатильность → не стабильный фейк
            self._stable_since.pop(symbol, None)
            return False

        # Помечаем момент начала stable_false (если ещё не помечен)
        if symbol not in self._stable_since:
            self._stable_since[symbol] = time.monotonic()

        return True

    def stable_hours(self, symbol: str) -> float:
        """Сколько часов токен непрерывно помечен как stable_false."""
        since = self._stable_since.get(symbol)
        if since is None:
            return 0.0
        return (time.monotonic() - since) / 3600.0

    def get_false_list(self) -> list[str]:
        """Список всех токенов с ложными стабильными спредами прямо сейчас."""
        return [sym for sym in self._history if self.is_stable_false(sym)]

    def remove(self, symbol: str) -> None:
        """Убрать токен из трекинга (например, после разблокировки)."""
        self._history.pop(symbol, None)
        self._stable_since.pop(symbol, None)
