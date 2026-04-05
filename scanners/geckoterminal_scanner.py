"""
GeckoTerminal API — бесплатный, без ключа, батч до 30 адресов за запрос.
Обновляется быстрее чем DexScreener search (~30с против 5-10 мин).
Поддерживает все основные сети.

API:
  GET https://api.geckoterminal.com/api/v2/simple/networks/{network}/token_price/{addresses}

Ответ:
  {"data": {"attributes": {"token_prices": {"0x1234...": "0.02928"}}}}

Использование:
  gecko = GeckoTerminalScanner(session)
  prices = await gecko.get_prices(tokens)  # {"UB": 0.02928, "SKATE": 0.003788}
  chain  = gecko.last_chain.get("UB")      # "bsc"
"""
from __future__ import annotations

import asyncio
import logging
import time

import aiohttp

import config

logger = logging.getLogger(__name__)

# Маппинг наших chain ID → GeckoTerminal network ID
_CHAIN_TO_NETWORK: dict[str, str] = {
    "ethereum":  "eth",
    "bsc":       "bsc",
    "base":      "base",
    "arbitrum":  "arbitrum",
    "polygon":   "polygon_pos",
    "avalanche": "avax",
    "optimism":  "optimism",
    "fantom":    "ftm",
    "zksync":    "zksync",
    "linea":     "linea",
    "mantle":    "mantle",
    "blast":     "blast",
    "scroll":    "scroll",
    "solana":    "solana",
}

# Приоритет сетей при выборе адреса для токена
_CHAIN_PRIORITY = [
    "bsc",
    "ethereum",
    "arbitrum",
    "base",
    "polygon",
    "avalanche",
    "optimism",
    "solana",
    "fantom",
    "blast",
    "scroll",
    "linea",
    "mantle",
    "zksync",
]

_BATCH_SIZE   = 30   # адресов за один запрос
_CONCURRENCY  = 3    # параллельных запросов
_BASE_URL     = "https://api.geckoterminal.com/api/v2/simple/networks"


class GeckoTerminalScanner:
    """
    Получает DEX цены через GeckoTerminal API.
    Батч до 30 адресов, все основные сети.
    Бесплатно, без ключа, rate limit ~30 req/min.

    Кэш: config.GECKO_TERMINAL_CACHE_TTL секунд (по умолчанию 30).
    """

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session    = session
        self._sem        = asyncio.Semaphore(_CONCURRENCY)
        # sym → (price, monotonic_ts)
        self._cache: dict[str, tuple[float, float]] = {}
        # sym → chain — какая сеть была использована для получения цены
        self.last_chain: dict[str, str] = {}

    async def get_prices(self, tokens: list[dict]) -> dict[str, float]:
        """
        Получить цены токенов через GeckoTerminal.

        tokens: список из tokens.json (должны иметь поле "addresses").
        Возвращает: {"SYM": price, ...} (только токены с ценой).
        """
        now = time.monotonic()
        ttl = getattr(config, "GECKO_TERMINAL_CACHE_TTL", 30)

        # Вернуть из кэша свежие цены
        cached_result: dict[str, float] = {}
        to_fetch: list[dict] = []

        for t in tokens:
            sym = t["symbol"]
            entry = self._cache.get(sym)
            if entry is not None:
                price, ts = entry
                if now - ts < ttl:
                    cached_result[sym] = price
                    continue
            to_fetch.append(t)

        if not to_fetch:
            return cached_result

        # Сгруппировать по сети (берём первый доступный адрес по приоритету)
        # network → [(sym, addr_lower)]
        by_network: dict[str, list[tuple[str, str]]] = {}
        # sym → chain_name (для last_chain)
        pending_chain: dict[str, str] = {}

        for t in to_fetch:
            sym       = t["symbol"]
            addresses = t.get("addresses") or {}

            # Поддержка старого формата
            if not addresses:
                eth = (t.get("ethereum_address") or "").strip()
                if eth:
                    addresses = {"ethereum": eth}
                sol = (t.get("solana_mint") or "").strip()
                if sol:
                    addresses["solana"] = sol

            chosen_chain: str | None = None
            chosen_addr:  str | None = None

            for chain in _CHAIN_PRIORITY:
                addr = addresses.get(chain, "").strip()
                if addr:
                    network = _CHAIN_TO_NETWORK.get(chain)
                    if network:
                        chosen_chain = chain
                        chosen_addr  = addr
                        break

            if chosen_chain and chosen_addr:
                network = _CHAIN_TO_NETWORK[chosen_chain]
                if network not in by_network:
                    by_network[network] = []
                by_network[network].append((sym, chosen_addr.lower()))
                pending_chain[sym] = chosen_chain

        if not by_network:
            return cached_result

        # Сформировать батчи по сетям и запустить параллельно
        tasks: list[asyncio.coroutine] = []
        task_meta: list[tuple[str, list[tuple[str, str]]]] = []  # (network, batch)

        for network, sym_addrs in by_network.items():
            for i in range(0, len(sym_addrs), _BATCH_SIZE):
                batch = sym_addrs[i : i + _BATCH_SIZE]
                tasks.append(self._fetch_batch(network, batch))
                task_meta.append((network, batch))

        results = await asyncio.gather(*tasks, return_exceptions=True)

        fetched: dict[str, float] = {}
        for (network, batch), result in zip(task_meta, results):
            if isinstance(result, dict):
                for sym, price in result.items():
                    fetched[sym] = price
                    self._cache[sym] = (price, now)
                    chain = pending_chain.get(sym, "?")
                    self.last_chain[sym] = chain

        logger.info(
            "[GeckoTerminal] %d новых цен (кэш: %d) | сетей: %d",
            len(fetched), len(cached_result), len(by_network),
        )

        return {**cached_result, **fetched}

    async def _fetch_batch(
        self, network: str, sym_addrs: list[tuple[str, str]]
    ) -> dict[str, float]:
        """Запросить один батч адресов для одной сети."""
        addr_to_sym = {addr: sym for sym, addr in sym_addrs}
        addresses   = ",".join(addr for _, addr in sym_addrs)
        url         = f"{_BASE_URL}/{network}/token_price/{addresses}"

        async with self._sem:
            try:
                timeout = aiohttp.ClientTimeout(total=10)
                async with self._session.get(url, timeout=timeout) as resp:
                    if resp.status == 429:
                        logger.warning("[GeckoTerminal] 429 на %s, пропускаем", network)
                        await asyncio.sleep(2)
                        return {}
                    if resp.status != 200:
                        logger.debug("[GeckoTerminal] %s HTTP %d", network, resp.status)
                        return {}

                    data = await resp.json()

            except (asyncio.TimeoutError, aiohttp.ClientError) as e:
                logger.debug("[GeckoTerminal] %s ошибка: %s", network, e)
                return {}

        token_prices: dict[str, str] = (
            data.get("data", {})
                .get("attributes", {})
                .get("token_prices", {})
        )

        result: dict[str, float] = {}
        for addr_raw, price_str in token_prices.items():
            sym = addr_to_sym.get(addr_raw.lower())
            if sym and price_str:
                try:
                    price = float(price_str)
                    if price > 0:
                        result[sym] = price
                except (ValueError, TypeError):
                    pass

        return result

    async def check_available(self) -> bool:
        """Быстрая проверка доступности API (USDT на ETH)."""
        try:
            url = f"{_BASE_URL}/eth/token_price/0xdac17f958d2ee523a2206206994597c13d831ec7"
            async with self._session.get(
                url, timeout=aiohttp.ClientTimeout(total=5)
            ) as resp:
                return resp.status == 200
        except Exception:
            return False
