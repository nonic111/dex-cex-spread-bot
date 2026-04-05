"""
Получает цены токенов на Solana через Jupiter Price API v2.
Батчинг: до 100 mint-адресов за запрос.
"""

import asyncio
from typing import Optional

import aiohttp

import config


_JUPITER_URLS = [
    "https://api.jup.ag/price/v2",
    "https://lite-api.jup.ag/price/v2",
]


class JupiterScanner:
    """Сканер цен Solana DEX через Jupiter Price API v2."""

    BASE_URL = _JUPITER_URLS[0]   # может быть переопределён _check_jupiter_available
    BATCH_SIZE = 100

    def __init__(self, session: aiohttp.ClientSession):
        self._session = session

    @staticmethod
    def _get_mint(token: dict) -> str:
        """Получить Solana mint из токена (поддержка обоих форматов)."""
        return (
            token.get("solana_mint")
            or (token.get("addresses") or {}).get("solana")
            or ""
        )

    async def get_prices(self, tokens: list[dict]) -> dict[str, float]:
        """
        Получить цены всех Solana-токенов.

        tokens: список токенов у которых есть solana_mint или addresses["solana"]
        Возвращает: {"BONK": 0.0000285, "WIF": 1.82, ...}
        """
        solana_tokens = [t for t in tokens if self._get_mint(t)]
        if not solana_tokens:
            return {}

        # Разбить на батчи по 100 mint-адресов
        batches = [
            solana_tokens[i : i + self.BATCH_SIZE]
            for i in range(0, len(solana_tokens), self.BATCH_SIZE)
        ]

        results: dict[str, float] = {}
        tasks = [self._fetch_batch(batch) for batch in batches]
        batch_results = await asyncio.gather(*tasks, return_exceptions=True)

        for batch, batch_result in zip(batches, batch_results):
            if isinstance(batch_result, Exception):
                print(f"[Jupiter] Ошибка батча: {batch_result}")
                continue
            results.update(batch_result)

        return results

    async def _fetch_batch(self, tokens: list[dict]) -> dict[str, float]:
        """Запросить цены одного батча (до 100 токенов)."""
        # mint → symbol маппинг для обратного поиска
        mint_to_symbol = {self._get_mint(t): t["symbol"] for t in tokens if self._get_mint(t)}
        ids_param = ",".join(mint_to_symbol.keys())

        timeout = aiohttp.ClientTimeout(total=config.REQUEST_TIMEOUT_SEC)

        for attempt in range(3):
            try:
                async with self._session.get(
                    self.BASE_URL,
                    params={"ids": ids_param},
                    timeout=timeout,
                ) as resp:
                    if resp.status == 429:
                        await asyncio.sleep(config.RATE_LIMIT_SLEEP_SEC)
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

            prices: dict[str, float] = {}
            for mint, info in data.get("data", {}).items():
                symbol = mint_to_symbol.get(mint)
                if not symbol:
                    continue
                try:
                    price = float(info["price"])
                    if price > 0:
                        prices[symbol] = price
                except (KeyError, ValueError, TypeError):
                    pass

            return prices

        return {}
