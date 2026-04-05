"""
Получает цены с MEXC.
Пробует несколько URL: futures → спот.
Если ENABLE_MEXC = False → сразу возвращает пустой результат.
"""

import asyncio
import re
import logging
from typing import Optional

import aiohttp

import config

logger = logging.getLogger(__name__)


def _normalize_mexc_symbol(raw: str) -> str:
    """'BONK_USDT' → 'BONK',  'BONKUSDT' → 'BONK'"""
    return re.sub(r'[_\-]?USDT$', '', raw.upper())


# URL-ы в порядке приоритета
_FUTURES_URLS = [
    "https://contract.mexc.com/api/v1/contract/ticker",
    "https://futures.mexc.com/api/v1/contract/ticker",
]

# Спот как последний fallback (цены близки, но не идентичны фьючерсам)
_SPOT_URL = "https://api.mexc.com/api/v3/ticker/price"


class MexcScanner:
    """Сканер цен MEXC (фьючерсы → спот как fallback)."""

    def __init__(self, session: aiohttp.ClientSession):
        self._session = session
        self._all_prices: dict[str, float] = {}
        self._target_mexc_symbols: set[str] = set()
        # Какой URL сработал — запоминаем чтобы не перебирать каждый раз
        self._working_url: Optional[str] = None
        self._use_spot: bool = False
        self._disabled: bool = not config.ENABLE_MEXC

        if self._disabled:
            logger.info("[MEXC] Отключён через config.ENABLE_MEXC = False")

    def set_target_symbols(self, mexc_symbols: list[str]) -> None:
        self._target_mexc_symbols = set(mexc_symbols)

    async def fetch_all(self) -> dict[str, float]:
        """
        Получить все цены MEXC за один запрос.
        Возвращает: {"BONK": 0.0000258, "WIF": 1.78, ...} (normalized symbols)
        """
        if self._disabled:
            return self._all_prices

        # Если уже знаем рабочий URL — используем его
        if self._working_url:
            prices = await self._fetch_from_url(self._working_url)
            if prices is not None:
                self._all_prices = prices
                return self._all_prices
            # URL перестал работать — сбрасываем и ищем снова
            self._working_url = None
            self._use_spot = False

        # Перебираем futures URL-ы
        for url in _FUTURES_URLS:
            prices = await self._fetch_futures(url)
            if prices is not None:
                self._working_url = url
                self._all_prices = prices
                logger.info("[MEXC] Рабочий URL: %s (%d тикеров)", url, len(prices))
                return self._all_prices

        # Fallback на спот
        prices = await self._fetch_spot()
        if prices is not None:
            self._working_url = _SPOT_URL
            self._use_spot = True
            self._all_prices = prices
            logger.warning("[MEXC] Futures недоступны, используем спот API (%d тикеров)", len(prices))
            return self._all_prices

        logger.warning("[MEXC] Все URL недоступны")
        return self._all_prices  # старый кэш

    async def _fetch_from_url(self, url: str) -> Optional[dict[str, float]]:
        """Универсальный fetch для запомненного рабочего URL."""
        if url == _SPOT_URL:
            return await self._fetch_spot()
        return await self._fetch_futures(url)

    async def _fetch_futures(self, url: str) -> Optional[dict[str, float]]:
        """Попытка получить фьючерсные тикеры."""
        timeout = aiohttp.ClientTimeout(total=config.REQUEST_TIMEOUT_SEC)
        try:
            async with self._session.get(url, timeout=timeout) as resp:
                if resp.status == 429:
                    await asyncio.sleep(config.RATE_LIMIT_SLEEP_SEC)
                    return None
                if resp.status != 200:
                    return None
                data = await resp.json()
        except Exception:
            return None

        items = data.get("data") or []
        if not isinstance(items, list):
            return None

        prices: dict[str, float] = {}
        for item in items:
            sym = item.get("symbol", "")
            if self._target_mexc_symbols and sym not in self._target_mexc_symbols:
                continue
            try:
                price = float(item.get("lastPrice") or 0)
                if price <= 0:
                    continue
            except (ValueError, TypeError):
                continue
            prices[_normalize_mexc_symbol(sym)] = price

        return prices if prices else None

    async def _fetch_spot(self) -> Optional[dict[str, float]]:
        """
        Спот API MEXC как последний fallback.
        Формат ответа: [{"symbol": "BONKUSDT", "price": "0.0000258"}, ...]
        """
        timeout = aiohttp.ClientTimeout(total=config.REQUEST_TIMEOUT_SEC)
        try:
            async with self._session.get(_SPOT_URL, timeout=timeout) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
        except Exception:
            return None

        if not isinstance(data, list):
            return None

        prices: dict[str, float] = {}
        for item in data:
            sym = item.get("symbol", "")
            if not sym.endswith("USDT"):
                continue
            # Если есть фильтр — применяем (спот символы типа "BONKUSDT")
            if self._target_mexc_symbols and sym not in self._target_mexc_symbols:
                continue
            try:
                price = float(item.get("price") or 0)
                if price <= 0:
                    continue
            except (ValueError, TypeError):
                continue
            prices[_normalize_mexc_symbol(sym)] = price

        return prices if prices else None

    async def get_prices(self, tokens: list[dict]) -> dict[str, float]:
        """Получить цены для конкретного списка токенов."""
        if self._disabled:
            return {}

        all_prices = await self.fetch_all()

        result: dict[str, float] = {}
        for token in tokens:
            sym = token["symbol"]
            mexc_info = token.get("cex", {}).get("mexc", {})
            mexc_sym = mexc_info.get("symbol", "")
            if not mexc_sym:
                continue
            norm = _normalize_mexc_symbol(mexc_sym)
            if norm in all_prices:
                result[sym] = all_prices[norm]

        return result
