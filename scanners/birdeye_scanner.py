"""
Получает цены Solana токенов через Birdeye API.

Birdeye — лучший агрегатор цен Solana DEX (Raydium, Orca, Meteora и др.).
Бесплатный API ключ: https://birdeye.so → Developer → Free tier.

Endpoint: GET /defi/multi_price
Параметры: list_address=mint1,mint2,...  (до 100 адресов)
Headers: X-API-KEY: <ключ>  +  x-chain: solana

Ответ:
{
  "data": {
    "<mint>": {"value": 0.00005826, "updateUnixTime": ..., "priceChange24h": ...}
  },
  "success": true
}
"""

import asyncio
import logging
from typing import Optional

import aiohttp

import config

logger = logging.getLogger(__name__)

_BASE_URL        = "https://public-api.birdeye.so"
_PRICE_URL       = f"{_BASE_URL}/defi/multi_price"
_PRICE_URL_SINGLE = f"{_BASE_URL}/defi/price"
_BATCH_SIZE = 100


class BirdeyeScanner:
    """Сканер цен Solana DEX через Birdeye API."""

    def __init__(self, session: aiohttp.ClientSession, api_key: str):
        self._session = session
        self._api_key = api_key
        self._headers = {
            "X-API-KEY": api_key,
            "x-chain":   "solana",
        }

    @staticmethod
    def _get_mint(token: dict) -> str:
        return (
            token.get("solana_mint")
            or (token.get("addresses") or {}).get("solana")
            or ""
        )

    async def get_prices(self, tokens: list[dict]) -> dict[str, float]:
        """
        Получить цены всех Solana токенов.
        Возвращает: {"BONK": 0.00000582, "WIF": 1.82, ...}
        """
        solana_tokens = [t for t in tokens if self._get_mint(t)]
        if not solana_tokens:
            return {}

        batches = [
            solana_tokens[i : i + _BATCH_SIZE]
            for i in range(0, len(solana_tokens), _BATCH_SIZE)
        ]

        results: dict[str, float] = {}
        tasks = [self._fetch_batch(batch) for batch in batches]
        batch_results = await asyncio.gather(*tasks, return_exceptions=True)

        for batch_result in batch_results:
            if isinstance(batch_result, Exception):
                logger.warning("[Birdeye] Ошибка батча: %s", batch_result)
                continue
            results.update(batch_result)

        if results:
            logger.info("[Birdeye] Цены для %d Solana токенов", len(results))
        return results

    async def _fetch_batch(self, tokens: list[dict]) -> dict[str, float]:
        mint_to_sym = {self._get_mint(t): t["symbol"] for t in tokens if self._get_mint(t)}
        params = {"list_address": ",".join(mint_to_sym.keys())}
        timeout = aiohttp.ClientTimeout(total=config.REQUEST_TIMEOUT_SEC + 3)

        for attempt in range(3):
            try:
                async with self._session.get(
                    _PRICE_URL,
                    params=params,
                    headers=self._headers,
                    timeout=timeout,
                ) as resp:
                    if resp.status == 401:
                        # /defi/multi_price может быть недоступен на free tier —
                        # пробуем одиночные запросы через /defi/price
                        logger.warning("[Birdeye] multi_price 401 — fallback на /defi/price")
                        return await self._fetch_single(mint_to_sym)
                    if resp.status == 429:
                        await asyncio.sleep(config.RATE_LIMIT_SLEEP_SEC * (attempt + 2))
                        continue
                    if resp.status != 200:
                        logger.warning("[Birdeye] HTTP %d", resp.status)
                        return {}
                    data = await resp.json()

            except asyncio.TimeoutError:
                return {}
            except aiohttp.ClientError as e:
                if attempt < 2:
                    await asyncio.sleep(1)
                    continue
                logger.warning("[Birdeye] ClientError: %s", e)
                return {}

            prices: dict[str, float] = {}
            for mint, info in (data.get("data") or {}).items():
                sym = mint_to_sym.get(mint)
                if not sym:
                    continue
                try:
                    price = float(info.get("value") or 0)
                    if price > 0:
                        prices[sym] = price
                except (TypeError, ValueError):
                    pass
            return prices

        return {}

    async def _fetch_single(self, mint_to_sym: dict[str, str]) -> dict[str, float]:
        """Fallback: одиночные запросы /defi/price для каждого mint."""
        timeout = aiohttp.ClientTimeout(total=config.REQUEST_TIMEOUT_SEC)
        prices: dict[str, float] = {}
        for mint, sym in mint_to_sym.items():
            try:
                async with self._session.get(
                    _PRICE_URL_SINGLE,
                    params={"address": mint},
                    headers=self._headers,
                    timeout=timeout,
                ) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json()
                    price = float((data.get("data") or {}).get("value") or 0)
                    if price > 0:
                        prices[sym] = price
            except Exception:
                continue
        return prices


async def check_birdeye_available(
    session: aiohttp.ClientSession,
    api_key: str,
) -> bool:
    """Проверить что Birdeye API ключ рабочий через /defi/price (одиночный endpoint)."""
    if not api_key:
        return False
    # Используем /defi/price (одиночный) — доступен на free tier,
    # в отличие от /defi/multi_price который может требовать платный план.
    url = f"{_BASE_URL}/defi/price"
    headers = {"X-API-KEY": api_key, "x-chain": "solana"}
    params  = {"address": "So11111111111111111111111111111111111111112"}  # SOL mint
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with session.get(url, headers=headers, params=params, timeout=timeout) as resp:
            if resp.status != 200:
                logger.warning("[Birdeye] check HTTP %d", resp.status)
                return False
            data = await resp.json()
            return bool((data.get("data") or {}).get("value"))
    except Exception as e:
        logger.warning("[Birdeye] check error: %s", e)
        return False
