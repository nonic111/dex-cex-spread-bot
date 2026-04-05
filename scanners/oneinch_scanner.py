"""
Получает цены токенов на Ethereum через DexScreener API.
DexScreener — бесплатный, без ключей, работает для всех сетей.

Fallback-стратегия:
1. DexScreener batch (до 30 адресов за запрос)
2. Если адрес не найден — пропустить
"""

import asyncio
from typing import Optional

import aiohttp

import config


class OneInchScanner:
    """Сканер цен Ethereum DEX через DexScreener."""

    DEXSCREENER_URL = "https://api.dexscreener.com/latest/dex/tokens/{addresses}"
    BATCH_SIZE = 30  # DexScreener ограничение

    def __init__(self, session: aiohttp.ClientSession):
        self._session = session

    async def get_prices(self, tokens: list[dict]) -> dict[str, float]:
        """
        Получить цены всех Ethereum-токенов.
        Возвращает: {"PEPE": 0.0000121, "FLOKI": 0.000234, ...}
        """
        eth_tokens = [t for t in tokens if t.get("ethereum_address")]
        if not eth_tokens:
            return {}

        batches = [
            eth_tokens[i : i + self.BATCH_SIZE]
            for i in range(0, len(eth_tokens), self.BATCH_SIZE)
        ]

        results: dict[str, float] = {}
        tasks = [self._fetch_batch(batch) for batch in batches]
        batch_results = await asyncio.gather(*tasks, return_exceptions=True)

        for batch_result in batch_results:
            if isinstance(batch_result, Exception):
                print(f"[1inch/DexScreener] Ошибка батча: {batch_result}")
                continue
            results.update(batch_result)

        return results

    async def _fetch_batch(self, tokens: list[dict]) -> dict[str, float]:
        """Запросить цены одного батча через DexScreener."""
        addr_to_symbol = {
            t["ethereum_address"].lower(): t["symbol"] for t in tokens
        }
        addresses = ",".join(addr_to_symbol.keys())
        url = self.DEXSCREENER_URL.format(addresses=addresses)

        timeout = aiohttp.ClientTimeout(total=config.REQUEST_TIMEOUT_SEC)

        for attempt in range(3):
            try:
                async with self._session.get(url, timeout=timeout) as resp:
                    if resp.status == 429:
                        await asyncio.sleep(config.RATE_LIMIT_SLEEP_SEC * 2)
                        continue
                    if resp.status != 200:
                        return {}
                    data = await resp.json()

            except asyncio.TimeoutError:
                return {}
            except aiohttp.ClientError as e:
                if attempt < 2:
                    await asyncio.sleep(1)
                    continue
                return {}

            # DexScreener возвращает список пар — берём лучшую по ликвидности
            # Структура: {"pairs": [{"baseToken": {"address": "0x..."}, "priceUsd": "0.0000121", ...}]}
            best_prices: dict[str, tuple[float, float]] = {}  # addr → (price, liquidity)

            for pair in data.get("pairs") or []:
                # Берём только Ethereum mainnet (chainId = "ethereum")
                if pair.get("chainId") != "ethereum":
                    continue

                base = pair.get("baseToken", {})
                addr = base.get("address", "").lower()

                if addr not in addr_to_symbol:
                    continue

                try:
                    price = float(pair.get("priceUsd") or 0)
                    liquidity = float((pair.get("liquidity") or {}).get("usd") or 0)
                except (ValueError, TypeError):
                    continue

                if price <= 0:
                    continue

                # Отфильтровать пулы с низкой ликвидностью — это фейки или трупы
                if liquidity < config.MIN_POOL_LIQUIDITY_USD:
                    continue

                # Выбрать пару с наибольшей ликвидностью
                existing = best_prices.get(addr)
                if existing is None or liquidity > existing[1]:
                    best_prices[addr] = (price, liquidity)

            return {
                addr_to_symbol[addr]: price
                for addr, (price, _) in best_prices.items()
            }

        return {}
