"""
CoinGecko верификатор — третий независимый источник цен.

Стратегия маппинга (надёжная):
  Используем /coins/list?include_platform=true — содержит contract addresses.
  Матчим токены по ethereum_address или solana_mint из tokens.json.
  Это избегает проблемы "несколько токенов с одинаковым символом".

Rate limit (бесплатный план): ~10-30 req/min.
Для наших 186 токенов = 1 батч-запрос цен (~1 req/min) — хорошо вписывается.

Периодическое обновление: раз в COINGECKO_UPDATE_INTERVAL_SEC (60 сек).
"""

import asyncio
import logging
import time
from typing import Optional

import aiohttp

import config

logger = logging.getLogger(__name__)

_LIST_URL   = "https://api.coingecko.com/api/v3/coins/list"
_PRICES_URL = "https://api.coingecko.com/api/v3/simple/price"

_LIST_CACHE_TTL  = 86_400   # 24 часа — список монет меняется редко
_PRICES_BATCH    = 250      # CoinGecko поддерживает до 250 ID за запрос


class CoinGeckoVerifier:
    """Получает и кэширует цены CoinGecko для верификации спредов."""

    def __init__(self, session: aiohttp.ClientSession):
        self._session     = session
        self._sem         = asyncio.Semaphore(1)    # один запрос за раз
        self._sym_to_id:  dict[str, str]   = {}     # SYMBOL → cg_id
        self._prices:     dict[str, float] = {}     # SYMBOL → price USD
        self._list_ts     = 0.0
        self._prices_ts   = 0.0
        self._mapped      = 0
        self._tokens:     list[dict]       = []     # сохраняем для повторной загрузки маппинга

    # ──────────────────────────────────────────
    # Публичный API
    # ──────────────────────────────────────────

    async def load_id_map(self, tokens: list[dict]) -> None:
        """
        Один раз при старте — загрузить маппинг symbol→cg_id по contract addresses.
        Кэшируется на 24 часа.
        """
        if tokens:
            self._tokens = tokens  # сохраняем для повторной загрузки в periodic_update

        if time.monotonic() - self._list_ts < _LIST_CACHE_TTL and self._sym_to_id:
            return

        logger.info("[CG] Загрузка coins/list (include_platform=true)...")
        coins = await self._fetch_list()
        if not coins:
            logger.warning("[CG] coins/list пустой — верификация недоступна")
            return

        # Построить индексы: eth_addr/sol_addr → cg_id
        eth_idx: dict[str, str] = {}
        sol_idx: dict[str, str] = {}
        sym_idx: dict[str, list[str]] = {}  # fallback: symbol → [ids]

        for coin in coins:
            cg_id    = coin.get("id", "")
            cg_sym   = coin.get("symbol", "").upper()
            platforms = coin.get("platforms") or {}

            eth_addr = (platforms.get("ethereum") or "").lower()
            sol_addr = platforms.get("solana", "")

            if eth_addr:
                eth_idx[eth_addr] = cg_id
            if sol_addr:
                sol_idx[sol_addr] = cg_id
            if cg_sym:
                sym_idx.setdefault(cg_sym, []).append(cg_id)

        # Матчить наши токены
        mapped = 0
        for token in tokens:
            sym  = token["symbol"]
            eth  = (token.get("ethereum_address") or "").strip().lower()
            sol  = (token.get("solana_mint") or "").strip()

            cg_id: Optional[str] = None

            # 1. По ethereum address (самый надёжный)
            if eth:
                cg_id = eth_idx.get(eth)

            # 2. По solana mint
            if cg_id is None and sol:
                cg_id = sol_idx.get(sol)

            # Fallback по символу НАМЕРЕННО ОТКЛЮЧЁН: один символ = десятки разных токенов.
            # Без address mapping CoinGecko взял бы первый попавшийся токен → неверная цена
            # → спред помечается verified/false_spread ошибочно.
            # Решение: добавить ethereum_address / solana_mint в tokens.json для нужного токена.

            if cg_id:
                self._sym_to_id[sym] = cg_id
                mapped += 1

        self._list_ts = time.monotonic()
        self._mapped  = mapped
        logger.info("[CG] Маппинг: %d/%d токенов → CoinGecko ID", mapped, len(tokens))

    async def get_prices(self) -> dict[str, float]:
        """Вернуть последний кэш цен. Обновление делается через periodic_update."""
        return dict(self._prices)

    async def fetch_prices_now(self) -> dict[str, float]:
        """Принудительно запросить цены прямо сейчас."""
        if not self._sym_to_id:
            return {}
        await self._update_prices()
        return dict(self._prices)

    async def periodic_update(self, interval_sec: int = None) -> None:
        """
        Фоновый цикл: обновлять цены каждые interval_sec секунд.
        Запускается как asyncio задача.
        Если маппинг пустой (сбой при старте) — повторно загружает его.
        """
        interval = interval_sec or config.COINGECKO_UPDATE_INTERVAL_SEC
        while True:
            try:
                # Маппинг пустой → retry (актуально после 429 при старте)
                if not self._sym_to_id and self._tokens:
                    logger.warning("[CG] Маппинг пустой — повторная попытка загрузки coins/list...")
                    self._list_ts = 0.0  # сбросить TTL чтобы принудить перезагрузку
                    await self.load_id_map(self._tokens)
                    if self._sym_to_id:
                        logger.info("[CG] Маппинг восстановлен: %d токенов", len(self._sym_to_id))
                    else:
                        logger.warning("[CG] Маппинг по-прежнему пустой (API недоступен?)")
                await self._update_prices()
            except Exception as e:
                logger.warning("[CG] periodic_update error: %s", e)
            await asyncio.sleep(interval)

    # ──────────────────────────────────────────
    # Внутренние методы
    # ──────────────────────────────────────────

    async def _fetch_list(self) -> list[dict]:
        """GET /coins/list?include_platform=true"""
        timeout = aiohttp.ClientTimeout(total=30)
        async with self._sem:
            for attempt in range(3):
                try:
                    async with self._session.get(
                        _LIST_URL,
                        params={"include_platform": "true"},
                        timeout=timeout,
                    ) as resp:
                        if resp.status == 429:
                            await asyncio.sleep(10 * (attempt + 1))
                            continue
                        if resp.status != 200:
                            logger.warning("[CG] list HTTP %d", resp.status)
                            return []
                        return await resp.json()
                except (asyncio.TimeoutError, aiohttp.ClientError) as e:
                    logger.warning("[CG] list error attempt %d: %s", attempt, e)
                    await asyncio.sleep(3)
        return []

    async def _update_prices(self) -> None:
        """Батч-запрос цен по всем известным CG ID."""
        if not self._sym_to_id:
            return

        # sym → id, id → [syms] (несколько символов могут иметь одинаковый id)
        id_to_syms: dict[str, list[str]] = {}
        for sym, cg_id in self._sym_to_id.items():
            id_to_syms.setdefault(cg_id, []).append(sym)

        all_ids = list(id_to_syms.keys())
        new_prices: dict[str, float] = {}

        for i in range(0, len(all_ids), _PRICES_BATCH):
            batch = all_ids[i : i + _PRICES_BATCH]
            result = await self._fetch_prices_batch(batch)
            for cg_id, price in result.items():
                for sym in id_to_syms.get(cg_id, []):
                    new_prices[sym] = price

        if new_prices:
            self._prices = new_prices
            self._prices_ts = time.monotonic()
            logger.info("[CG] Цены обновлены: %d токенов", len(new_prices))

    async def _fetch_prices_batch(self, ids: list[str]) -> dict[str, float]:
        """GET /simple/price?ids=...&vs_currencies=usd"""
        timeout = aiohttp.ClientTimeout(total=15)
        params  = {"ids": ",".join(ids), "vs_currencies": "usd"}

        async with self._sem:
            for attempt in range(3):
                try:
                    async with self._session.get(
                        _PRICES_URL, params=params, timeout=timeout
                    ) as resp:
                        if resp.status == 429:
                            wait = 15.0 * (attempt + 1)
                            logger.warning("[CG] 429, ждём %.0fс", wait)
                            await asyncio.sleep(wait)
                            continue
                        if resp.status != 200:
                            logger.warning("[CG] price HTTP %d", resp.status)
                            return {}
                        data = await resp.json()
                        return {
                            cg_id: float(info.get("usd", 0))
                            for cg_id, info in data.items()
                            if isinstance(info, dict) and info.get("usd")
                        }
                except (asyncio.TimeoutError, aiohttp.ClientError) as e:
                    if attempt < 2:
                        await asyncio.sleep(2)
                        continue
                    logger.warning("[CG] price error: %s", e)
        return {}

    @property
    def mapped_count(self) -> int:
        return self._mapped

    @property
    def prices_age_sec(self) -> float:
        return time.monotonic() - self._prices_ts if self._prices_ts else float("inf")
