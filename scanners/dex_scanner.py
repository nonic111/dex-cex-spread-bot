"""
Единый DEX сканер через DexScreener.

Два режима поиска цены для каждого токена:
  1. Батч по адресу  — /latest/dex/tokens/{addr,...}   (быстро, ~35 токенов сразу)
  2. Search fallback — /latest/dex/search?q={SYMBOL}   (по одному, для ненайденных)

Почему address-батч часто не работает для крупных токенов:
  AAVE/UNI/LINK на L2 имеют ДРУГИЕ адреса чем на L1 mainnet.
  DexScreener не связывает L1-адрес с L2-пулами.
  Search API находит токен по символу на ЛЮБОЙ сети.

Верификация search результатов:
  - Solana токены: проверяем что baseToken.address == ожидаемый mint
    (на Solana адрес токена один и тот же на всех DEX)
  - EVM токены: адрес L2 отличается от L1, верификация не применяется,
    но используется строгий sanity ratio (config.MAX_SEARCH_SPREAD_RATIO)

Метаданные цены (last_price_meta):
  {symbol: {"chain": "ethereum", "method": "addr"|"search", "pair_address": "0x..."}}

Кэш результатов Search: 60 сек — последующие циклы не делают повторных запросов.

Фильтр сетей:
  - Solana токены → строго chainId == "solana" (защита от фейков)
  - EVM токены    → любая цепочка из ALLOWED_EVM_CHAINS
"""

import asyncio
import logging
import time

import aiohttp

import config

logger = logging.getLogger(__name__)

_ADDR_URL   = "https://api.dexscreener.com/latest/dex/tokens/{addresses}"
_SEARCH_URL = "https://api.dexscreener.com/latest/dex/search"

_ADDR_BATCH_SIZE    = 30   # адресов в одном /tokens запросе
_ADDR_CONCURRENCY   = 5    # параллельных /tokens запросов
_SEARCH_CONCURRENCY = 2    # параллельных /search запросов (снижено для избежания 429)
_SEARCH_CACHE_TTL   = 600  # секунд кэшировать результат search (10 минут)
_SEARCH_REQUEST_GAP = 1.0  # задержка между search запросами (сек)

ALLOWED_EVM_CHAINS = frozenset({
    "ethereum",
    "arbitrum",
    "base",
    "optimism",
    "polygon",
    "bsc",
    "avalanche",
    "zksync",
    "linea",
    # Новые сети
    "fantom",
    "mantle",
    "blast",
    "scroll",
    "manta",
    "mode",
    "metis",
    "celo",
    "gnosis",
    "aurora",
})

# Приоритет адресов для addr-батча: выбираем по этому порядку
# (первый найденный адрес из списка идёт в батч)
ADDR_CHAIN_PRIORITY = [
    "solana",
    "ethereum",
    "arbitrum",
    "base",
    "bsc",
    "polygon",
    "avalanche",
    "optimism",
    "zksync",
    "linea",
    "fantom",
    "blast",
    "scroll",
    "mantle",
]

# Короткие аббревиатуры сетей для отображения в таблице
_CHAIN_SHORT = {
    "ethereum":  "eth",
    "arbitrum":  "arb",
    "base":      "base",
    "optimism":  "opt",
    "polygon":   "poly",
    "bsc":       "bsc",
    "avalanche": "avax",
    "zksync":    "zk",
    "linea":     "lin",
    "solana":    "sol",
    "fantom":    "ftm",
    "mantle":    "mnt",
    "blast":     "blst",
    "scroll":    "scrl",
    "manta":     "manta",
    "mode":      "mode",
}


def _search_symbol(sym: str) -> str:
    """
    Нормализовать символ для Search API.
    "1000PEPE" → "PEPE"  (биржа торгует 1000 штук, DEX — отдельный токен)
    "10000BOME" → "BOME"
    """
    for prefix in ("10000", "1000"):
        if sym.startswith(prefix) and len(sym) > len(prefix):
            return sym[len(prefix):]
    return sym


def _chain_ok(chain_id: str, token_type: str) -> bool:
    if token_type == "solana":
        return chain_id == "solana"
    return chain_id in ALLOWED_EVM_CHAINS


def _safe_float(val) -> float:
    """Безопасно конвертировать любое значение в float."""
    if val is None:
        return 0.0
    try:
        return float(val)
    except (ValueError, TypeError, AttributeError):
        return 0.0


def _safe_int(val) -> int:
    """Безопасно конвертировать любое значение в int."""
    if val is None:
        return 0
    try:
        return int(float(val))
    except (ValueError, TypeError, AttributeError):
        return 0


def _pool_alive(
    pair: dict,
    min_liq: float,
) -> tuple[bool, float, float, int]:
    """
    Проверить что пул живой по трём критериям:
      1. ликвидность >= min_liq
      2. объём за 24ч >= MIN_POOL_VOLUME_24H_USD
      3. транзакций за 24ч >= MIN_POOL_TXNS_24H

    Возвращает (ok, liq, vol24h, txns24h).
    Мёртвый пул (например SXP $3/day) отфильтровывается даже при достаточной ликвидности.

    Использует _safe_float/_safe_int чтобы не упасть на нестандартных ответах API.
    """
    liq_raw    = (pair.get("liquidity") or {})
    vol_raw    = (pair.get("volume") or {})
    txns_raw   = (pair.get("txns") or {})
    txns_h24   = txns_raw.get("h24") if isinstance(txns_raw, dict) else {}

    # Безопасное чтение — защита от нестандартных форматов DexScreener
    liq    = _safe_float(liq_raw.get("usd") if isinstance(liq_raw, dict) else liq_raw)
    vol24h = _safe_float(vol_raw.get("h24") if isinstance(vol_raw, dict) else vol_raw)
    buys   = _safe_int((txns_h24 or {}).get("buys", 0))
    sells  = _safe_int((txns_h24 or {}).get("sells", 0))
    txns24 = buys + sells

    if liq < min_liq:
        return False, liq, vol24h, txns24
    if vol24h < config.MIN_POOL_VOLUME_24H_USD:
        return False, liq, vol24h, txns24
    if txns24 < config.MIN_POOL_TXNS_24H:
        return False, liq, vol24h, txns24

    return True, liq, vol24h, txns24


def dex_source_label(meta: dict) -> str:
    """
    Краткий ярлык источника DEX цены для вывода в таблице.
    Примеры: "bsc" (addr), "arb*" (search), "bsc~" (gecko), "jup" (Jupiter)
    * = search (устаревшие, 5-10 мин)
    ~ = GeckoTerminal (свежие, 30с)
    """
    chain  = meta.get("chain", "?")
    method = meta.get("method", "addr")
    if method in ("jupiter", "birdeye"):
        return method[:3]   # "jup" или "bir"
    if method == "gecko":
        short = _CHAIN_SHORT.get(chain, chain[:4])
        return f"{short}~"
    short  = _CHAIN_SHORT.get(chain, chain[:4])
    return f"{short}*" if method == "search" else short


def dex_screener_url(meta: dict) -> str | None:
    """Ссылка на пару в DexScreener."""
    chain = meta.get("chain", "")
    pa    = meta.get("pair_address", "")
    if chain and pa:
        return f"https://dexscreener.com/{chain}/{pa}"
    return None


class _MissInfo:
    __slots__ = ("sym", "addr", "chain", "pairs_total", "pairs_wrong_chain",
                 "pairs_low_liq", "pairs_dead_activity", "max_liq", "max_vol24h",
                 "found_chains")

    def __init__(self, sym: str, addr: str, chain: str):
        self.sym                 = sym
        self.addr                = addr
        self.chain               = chain
        self.pairs_total         = 0
        self.pairs_wrong_chain   = 0
        self.pairs_low_liq       = 0
        self.pairs_dead_activity = 0   # пулы с liq OK, но vol/txns < порога
        self.max_liq             = 0.0
        self.max_vol24h          = 0.0
        self.found_chains: set[str] = set()


class DexScanner:
    """Сканер цен DEX: address-батч → search fallback."""

    def __init__(self, session: aiohttp.ClientSession):
        self._session     = session
        self._addr_sem    = asyncio.Semaphore(_ADDR_CONCURRENCY)
        self._search_sem  = asyncio.Semaphore(_SEARCH_CONCURRENCY)
        # search_sym → (price, monotonic_ts) — кэш search результатов
        self._search_cache: dict[str, tuple[float, float]] = {}
        # search_sym → meta dict — метаданные последнего успешного search
        self._search_meta_cache: dict[str, dict] = {}
        # Диагностика пропущенных (обновляется при каждом get_prices)
        self.last_misses: dict[str, _MissInfo] = {}
        # Метаданные найденных цен: sym → {chain, method, pair_address}
        self.last_price_meta: dict[str, dict] = {}

    # ──────────────────────────────────────────
    # Публичный API
    # ──────────────────────────────────────────

    async def get_prices(
        self,
        tokens: list[dict],
        do_search: bool = True,
    ) -> dict[str, float]:
        """
        Получить цены всех DEX-токенов.
        Шаг 1: батч по адресам (быстро, каждый цикл).
        Шаг 2: search fallback для ненайденных (do_search=True — делать HTTP;
                do_search=False — только из кэша, без новых запросов).
        """
        if not tokens:
            return {}

        self.last_price_meta = {}

        # lower_addr → (symbol, token_type, original_addr)
        lower_map = self._build_lower_map(tokens)
        if not lower_map:
            return {}

        # Шаг 1 — адресный батч
        addr_prices = await self._fetch_by_address(lower_map)

        # Шаг 2 — search для ненайденных (HTTP или только кэш)
        missing = [t for t in tokens if t["symbol"] not in addr_prices]
        search_prices: dict[str, float] = {}
        if missing:
            search_prices = await self._fetch_by_search(missing, do_search=do_search)

        all_prices = {**addr_prices, **search_prices}

        # Убрать найденные из miss-трекинга
        found = set(all_prices.keys())
        self.last_misses = {k: v for k, v in self.last_misses.items()
                            if v.sym not in found}

        logger.info(
            "[DEX] addr=%d search=%d total=%d/%d (http_search=%s)",
            len(addr_prices), len(search_prices), len(all_prices), len(tokens),
            "on" if do_search else "cache-only",
        )
        if not all_prices and tokens:
            logger.warning(
                "[DEX] ⚠️ Получено 0 цен из %d токенов — возможен 429 или смена API",
                len(tokens),
            )
        return all_prices

    async def warmup_search_cache(self, tokens: list[dict]) -> None:
        """
        Прогреть search кэш в фоне после первого (addr-only) цикла.
        Вызывается один раз как asyncio.Task — не блокирует основной цикл.
        Пропускает токены, уже найденные addr-батчем.
        """
        # Токены без цены из addr-батча — именно они нужны search
        missing = [t for t in tokens if t["symbol"] not in self.last_price_meta]
        if not missing:
            logger.info("[DEX] Прогрев search: все токены уже найдены addr-батчем")
            return
        logger.info("[DEX] Прогрев search кэша в фоне: %d токенов...", len(missing))
        count = 0
        for t in missing:
            search_sym = _search_symbol(t["symbol"])
            cached = self._search_cache.get(search_sym)
            if cached and time.monotonic() - cached[1] < _SEARCH_CACHE_TTL:
                continue
            try:
                await self._search_one(t, do_search=True)
                count += 1
            except Exception as e:
                logger.debug("[DEX] Прогрев %s: %s", t["symbol"], e)
        logger.info("[DEX] Прогрев search завершён: %d записей в кэш", count)

    def get_miss_report(self, top_n: int = 20) -> str:
        """Детальный отчёт о токенах без цены для --debug режима."""
        if not self.last_misses:
            return "  (все токены получили цену)"

        lines = [f"  [DexScreener] Без цены после addr+search: {len(self.last_misses)} токенов"]
        by_reason = sorted(self.last_misses.values(), key=lambda m: (-m.pairs_total, m.sym))

        for m in by_reason[:top_n]:
            if m.pairs_total == 0:
                reason = "0 пар (не в DexScreener)"
            elif m.pairs_wrong_chain > 0 and m.pairs_low_liq == 0 and m.pairs_dead_activity == 0:
                chains = ", ".join(sorted(m.found_chains)[:4])
                reason = f"сети не в ALLOWED: [{chains}]"
            elif m.pairs_dead_activity > 0:
                reason = (
                    f"мёртвый пул: liq=${m.max_liq:,.0f} "
                    f"vol24h=${m.max_vol24h:,.0f} "
                    f"(мин vol=${config.MIN_POOL_VOLUME_24H_USD:,})"
                )
            elif m.pairs_low_liq > 0:
                reason = f"liq < ${config.MIN_POOL_LIQUIDITY_USD/1000:.0f}K (макс ${m.max_liq:,.0f})"
            else:
                reason = f"{m.pairs_total} пар (прочие)"

            addr_s = m.addr[:16] + "..." if len(m.addr) > 16 else m.addr
            lines.append(f"  {m.sym:<12} {addr_s:<20} → {reason}")

        if len(self.last_misses) > top_n:
            lines.append(f"  ... и ещё {len(self.last_misses) - top_n}")
        return "\n".join(lines)

    # ──────────────────────────────────────────
    # Внутренние методы
    # ──────────────────────────────────────────

    def _build_lower_map(self, tokens: list[dict]) -> dict[str, tuple[str, str, str]]:
        """
        lower_addr → (symbol, token_type, original_addr).

        Поддерживает два формата tokens.json:
          Новый: token["addresses"] = {"solana": "...", "ethereum": "...", ...}
          Старый: token["solana_mint"] / token["ethereum_address"]

        Для addr-батча берём по 2 адреса на токен:
          1. Solana (если есть) — самый надёжный
          2. Лучший EVM адрес по приоритету цепочки
        """
        lower_map: dict[str, tuple[str, str, str]] = {}

        for token in tokens:
            sym = token["symbol"]
            addresses = token.get("addresses") or {}

            if addresses:
                # ── Новый формат: addresses dict ──────────────────────
                added = 0

                # Шаг 1: Solana (высший приоритет)
                sol_addr = addresses.get("solana", "").strip()
                if sol_addr:
                    lower_map[sol_addr.lower()] = (sym, "solana", sol_addr)
                    added += 1

                # Шаг 2: Лучший EVM адрес по приоритету
                for chain in ADDR_CHAIN_PRIORITY:
                    if chain == "solana":
                        continue
                    evm_addr = addresses.get(chain, "").strip()
                    if evm_addr:
                        lower_key = evm_addr.lower()
                        if lower_key not in lower_map:
                            lower_map[lower_key] = (sym, chain, evm_addr)
                        added += 1
                        break   # берём только один EVM адрес

            else:
                # ── Старый формат: backward compat ────────────────────
                mint = (token.get("solana_mint") or "").strip()
                eth  = (token.get("ethereum_address") or "").strip().lower()
                if eth:
                    lower_map[eth] = (sym, "ethereum", eth)
                if mint:
                    lower_map[mint.lower()] = (sym, "solana", mint)

        return lower_map

    # ── Шаг 1: адресный батч ─────────────────

    async def _fetch_by_address(
        self, lower_map: dict[str, tuple[str, str, str]]
    ) -> dict[str, float]:
        original_addrs = [orig for (_, _, orig) in lower_map.values()]
        batches = [
            original_addrs[i : i + _ADDR_BATCH_SIZE]
            for i in range(0, len(original_addrs), _ADDR_BATCH_SIZE)
        ]

        self.last_misses = {
            lower: _MissInfo(sym, orig, chain)
            for lower, (sym, chain, orig) in lower_map.items()
        }

        tasks = [self._addr_batch(b, lower_map) for b in batches]
        batch_results = await asyncio.gather(*tasks, return_exceptions=True)

        results: dict[str, float] = {}
        for i, br in enumerate(batch_results):
            if isinstance(br, Exception):
                logger.warning("[Addr] батч %d/%d: %s", i + 1, len(batches), br)
                continue
            # br = {sym: {"price", "chain", "pair_address", "liq", "vol24h"}}
            for sym, info in br.items():
                results[sym] = info["price"]
                self.last_price_meta[sym] = {
                    "chain":        info["chain"],
                    "method":       "addr",
                    "pair_address": info["pair_address"],
                    "liq":          info.get("liq", 0.0),
                    "vol24h":       info.get("vol24h", 0.0),
                }

        found = set(results.keys())
        self.last_misses = {k: v for k, v in self.last_misses.items()
                            if v.sym not in found}

        logger.info("[Addr] %d батч(ей) → %d/%d токенов",
                    len(batches), len(results), len(lower_map))
        return results

    async def _addr_batch(
        self,
        original_addrs: list[str],
        lower_map: dict[str, tuple[str, str, str]],
    ) -> dict[str, dict]:
        """Возвращает {sym: {price, chain, pair_address}}."""
        url = _ADDR_URL.format(addresses=",".join(original_addrs))
        timeout = aiohttp.ClientTimeout(total=config.REQUEST_TIMEOUT_SEC + 5)

        async with self._addr_sem:
            for attempt in range(3):
                try:
                    async with self._session.get(url, timeout=timeout) as resp:
                        if resp.status == 429:
                            await asyncio.sleep(config.RATE_LIMIT_SLEEP_SEC * (attempt + 2))
                            continue
                        if resp.status != 200:
                            logger.warning("[Addr] HTTP %d | %s", resp.status, url[:100])
                            return {}
                        data = await resp.json()
                except asyncio.TimeoutError:
                    return {}
                except aiohttp.ClientError:
                    if attempt < 2:
                        await asyncio.sleep(1)
                        continue
                    return {}

                # best: lower_key → (price, liq, vol24h, chain_id, pair_address)
                best: dict[str, tuple[float, float, float, str, str]] = {}

                for pair in data.get("pairs") or []:
                    chain_id     = pair.get("chainId", "")
                    raw_addr     = (pair.get("baseToken") or {}).get("address", "")
                    pair_address = pair.get("pairAddress", "")
                    lower_key    = raw_addr.lower()

                    info = lower_map.get(lower_key)
                    if info is None:
                        continue
                    sym, token_type, _ = info
                    miss = self.last_misses.get(lower_key)
                    if miss:
                        miss.pairs_total += 1

                    if not _chain_ok(chain_id, token_type):
                        if miss:
                            miss.pairs_wrong_chain += 1
                            miss.found_chains.add(chain_id)
                        continue

                    try:
                        price = float(pair.get("priceUsd") or 0)
                    except (ValueError, TypeError):
                        continue
                    if price <= 0:
                        continue

                    alive, liq, vol24h, txns24 = _pool_alive(
                        pair, config.MIN_POOL_LIQUIDITY_USD
                    )
                    if miss:
                        if liq > miss.max_liq:
                            miss.max_liq = liq
                        if vol24h > miss.max_vol24h:
                            miss.max_vol24h = vol24h

                    if not alive:
                        if miss:
                            if liq < config.MIN_POOL_LIQUIDITY_USD:
                                miss.pairs_low_liq += 1
                            else:
                                miss.pairs_dead_activity += 1
                        continue

                    existing = best.get(lower_key)
                    if existing is None or liq > existing[1]:
                        best[lower_key] = (price, liq, vol24h, chain_id, pair_address)

                result: dict[str, dict] = {}
                for lower_key, (price, liq, vol24h, chain_id, pair_address) in best.items():
                    info = lower_map.get(lower_key)
                    if info:
                        result[info[0]] = {
                            "price":        price,
                            "chain":        chain_id,
                            "pair_address": pair_address,
                            "liq":          liq,
                            "vol24h":       vol24h,
                        }
                return result

        return {}

    # ── Шаг 2: search fallback ───────────────

    async def _fetch_by_search(
        self,
        tokens: list[dict],
        do_search: bool = True,
    ) -> dict[str, float]:
        """Поиск по символу для токенов не найденных по адресу."""
        tasks = [self._search_one(t, do_search=do_search) for t in tokens]
        results_list = await asyncio.gather(*tasks, return_exceptions=True)

        prices: dict[str, float] = {}
        found_count = 0
        for token, result in zip(tokens, results_list):
            if isinstance(result, Exception) or result is None:
                continue
            prices[token["symbol"]] = result
            found_count += 1

        logger.info("[Search] %d/%d токенов найдено по символу",
                    found_count, len(tokens))
        return prices

    async def _search_one(self, token: dict, do_search: bool = True) -> float | None:
        """Поиск цены одного токена через DexScreener Search API."""
        sym        = token["symbol"]
        search_sym = _search_symbol(sym)       # "1000PEPE" → "PEPE"

        # Поддержка обоих форматов: новый (addresses dict) и старый (solana_mint)
        addresses  = token.get("addresses") or {}
        sol_mint   = addresses.get("solana") or token.get("solana_mint") or ""
        token_type = "solana" if sol_mint else "ethereum"
        # Ожидаемый адрес: для Solana — mint (верифицируем), для EVM — None (L2 адрес другой)
        expected_addr = sol_mint if token_type == "solana" else None

        # Проверить кэш
        cached = self._search_cache.get(search_sym)
        if cached is not None:
            price, ts = cached
            if time.monotonic() - ts < _SEARCH_CACHE_TTL:
                # Восстанавливаем метаданные из кэша
                meta = self._search_meta_cache.get(search_sym)
                if meta and price:
                    self.last_price_meta[sym] = meta
                return price if price else None

        # Если HTTP запросы запрещены (do_search=False) — только из кэша
        if not do_search:
            return None

        result = await self._do_search(search_sym, token_type, expected_addr)

        if result is not None:
            price, chain_id, pair_address, liq, vol24h = result
            meta = {
                "chain":        chain_id,
                "method":       "search",
                "pair_address": pair_address,
                "liq":          liq,
                "vol24h":       vol24h,
            }
            self._search_cache[search_sym] = (price, time.monotonic())
            self._search_meta_cache[search_sym] = meta
            self.last_price_meta[sym] = meta
            return price
        else:
            self._search_cache[search_sym] = (0.0, time.monotonic())
            return None

    async def _do_search(
        self,
        symbol: str,
        token_type: str,
        expected_addr: str | None,
    ) -> tuple[float, str, str, float, float] | None:
        """
        Один запрос к Search API.
        Возвращает (price, chain_id, pair_address, liq, vol24h) или None.

        Верификация адреса:
          - Solana: baseToken.address должен совпадать с expected_addr (solana_mint)
          - EVM: пропускаем (L2 адрес токена отличается от L1)

        Ликвидность: MIN_SEARCH_POOL_LIQUIDITY_USD (строже чем для addr-батча).
        Активность: MIN_POOL_VOLUME_24H_USD + MIN_POOL_TXNS_24H.
        """
        timeout = aiohttp.ClientTimeout(total=config.REQUEST_TIMEOUT_SEC + 3)

        async with self._search_sem:
            # Задержка между search запросами чтобы не получить 429
            await asyncio.sleep(_SEARCH_REQUEST_GAP)
            for attempt in range(2):
                try:
                    async with self._session.get(
                        _SEARCH_URL, params={"q": symbol}, timeout=timeout
                    ) as resp:
                        if resp.status == 429:
                            wait = 3.0 * (attempt + 1)
                            logger.warning("[Search] 429, ждём %.0fс", wait)
                            await asyncio.sleep(wait)
                            continue
                        if resp.status != 200:
                            return None
                        data = await resp.json()

                except (asyncio.TimeoutError, aiohttp.ClientError):
                    if attempt == 0:
                        await asyncio.sleep(0.5)
                        continue
                    return None

                best_price:  float | None = None
                best_liq   = 0.0
                best_vol24h = 0.0
                best_chain = ""
                best_pa    = ""

                pairs_total    = 0
                pairs_rejected = 0

                for pair in data.get("pairs") or []:
                    chain_id     = pair.get("chainId", "")
                    pair_address = pair.get("pairAddress", "")
                    base         = pair.get("baseToken") or {}
                    base_sym     = base.get("symbol", "").upper()
                    base_addr    = base.get("address", "")

                    if not _chain_ok(chain_id, token_type):
                        continue

                    # Принимаем только пары где наш токен — BASE
                    if base_sym != symbol.upper():
                        continue

                    # Верификация адреса для Solana:
                    # mint одинаковый на всех Solana DEX — если не совпадает, это другой токен
                    if expected_addr and token_type == "solana":
                        if base_addr.lower() != expected_addr.lower():
                            logger.debug(
                                "[Search] %s: addr mismatch sol=%s found=%s — пропуск",
                                symbol, expected_addr[:8], base_addr[:8],
                            )
                            continue

                    price = _safe_float(pair.get("priceUsd"))
                    if price <= 0:
                        continue

                    pairs_total += 1

                    # Строгий фильтр для search: liq $50K + vol $1K + txns 10
                    alive, liq, vol24h, txns24 = _pool_alive(
                        pair, config.MIN_SEARCH_POOL_LIQUIDITY_USD
                    )
                    if not alive:
                        pairs_rejected += 1
                        logger.debug(
                            "[Search] %s: пул отклонён — liq=$%.0f vol24h=$%.0f txns=%d "
                            "(мин liq=$%d vol=$%d txns=%d) chain=%s",
                            symbol, liq, vol24h, txns24,
                            config.MIN_SEARCH_POOL_LIQUIDITY_USD,
                            config.MIN_POOL_VOLUME_24H_USD,
                            config.MIN_POOL_TXNS_24H,
                            chain_id,
                        )
                        continue

                    if liq > best_liq:
                        best_liq    = liq
                        best_vol24h = vol24h
                        best_price  = price
                        best_chain  = chain_id
                        best_pa     = pair_address

                if best_price is not None:
                    logger.info(
                        "[Search] %s: найдено liq=$%.0f vol24h=$%.0f chain=%s "
                        "(%d пар, %d отклонено)",
                        symbol, best_liq, best_vol24h, best_chain,
                        pairs_total, pairs_rejected,
                    )
                    return (best_price, best_chain, best_pa, best_liq, best_vol24h)

                if pairs_rejected > 0:
                    logger.info(
                        "[Search] %s: все %d пул(ов) не прошли фильтр активности",
                        symbol, pairs_rejected,
                    )
                return None

        return None
