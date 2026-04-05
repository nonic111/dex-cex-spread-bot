"""
Получает список токенов торгующихся И на DEX (мульти-сеть) И на CEX (Bybit/MEXC).
Запускается один раз или раз в день для обновления tokens.json.

Источники адресов:
  1. CoinGecko coins/list?include_platform=true  → адреса на ВСЕХ сетях за 1 запрос
  2. Solana hardcoded  → mint-адреса новых мемкоинов (ещё нет на CoinGecko)
  3. 1inch Ethereum    → fallback для ETH L1

Источники CEX:
  1. Bybit futures (linear)  → ~550 пар
  2. Bybit spot              → ~1000 пар (больше мелких токенов)
  3. MEXC futures            → ~600 пар
  4. MEXC spot (fallback)    → если futures недоступны

Запуск: python token_list_builder.py
"""

import asyncio
import json
import re
import sys
from datetime import datetime, timezone
from typing import Optional

import aiohttp

import config


# ──────────────────────────────────────────────
# Маппинг CoinGecko platform → DexScreener chainId
# ──────────────────────────────────────────────

PLATFORM_MAP: dict[str, str] = {
    "ethereum":                "ethereum",
    "solana":                  "solana",
    "arbitrum-one":            "arbitrum",
    "base":                    "base",
    "optimistic-ethereum":     "optimism",
    "polygon-pos":             "polygon",
    "binance-smart-chain":     "bsc",
    "avalanche":               "avalanche",
    "fantom":                  "fantom",
    "zksync":                  "zksync",
    "linea":                   "linea",
    "mantle":                  "mantle",
    "blast":                   "blast",
    "scroll":                  "scroll",
    "the-open-network":        "ton",
    "aptos":                   "aptos",
    "sui":                     "sui",
    "near-protocol":           "near",
    "sei-network":             "sei",
    "injective":               "injective",
    "starknet":                "starknet",
}


# ──────────────────────────────────────────────
# Хардкод популярных Solana токенов
# Используется для новых мемкоинов ещё не попавших на CoinGecko
# ──────────────────────────────────────────────

SOLANA_HARDCODED: list[dict] = [
    {"symbol": "SOL",       "mint": "So11111111111111111111111111111111111111112",    "decimals": 9},
    {"symbol": "BONK",      "mint": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", "decimals": 5},
    {"symbol": "WIF",       "mint": "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm", "decimals": 6},
    {"symbol": "POPCAT",    "mint": "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr", "decimals": 9},
    {"symbol": "BOME",      "mint": "ukHH6c7mMyiWCf1b9pnWe25TSpkDDt3H5pQZgZ74J82",  "decimals": 6},
    {"symbol": "MEW",       "mint": "MEW1gQWJ3nEXg2qgERiKu7FAFj79PHvQVREQUzScPP5",  "decimals": 5},
    {"symbol": "SLERF",     "mint": "7BgBvyjrZX1YKz4oh9mjb8ZScatkkwb8DzFx7LoiVkM3", "decimals": 9},
    {"symbol": "MYRO",      "mint": "HhJpBhRRn4g56VsyLuT8DL5Bv31HkXqsrahTTUCZeZg4", "decimals": 9},
    {"symbol": "WEN",       "mint": "WENWENvqqNya429ubCdR81ZmD69brwQaaBYY6p3LCpk",  "decimals": 5},
    {"symbol": "JUP",       "mint": "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",  "decimals": 6},
    {"symbol": "JTO",       "mint": "jtojtomepa8beP8AuQc6eXt5FriJwfFMwQx2v2f9mCL",  "decimals": 9},
    {"symbol": "PYTH",      "mint": "HZ1JovNiVvGrGNiiYvEozEVgZ58xaU3RKwX8eACQBCt3", "decimals": 6},
    {"symbol": "RAY",       "mint": "4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R", "decimals": 6},
    {"symbol": "TNSR",      "mint": "TNSRxcUxoT9xBG3de7PiJyTDYu7kskLqcpddxnEJAS6",  "decimals": 9},
    {"symbol": "W",         "mint": "85VBFQZC9TZkfaptBWjvUw7YbZjy52A6mjtPGjstQAmQ", "decimals": 6},
    {"symbol": "RENDER",    "mint": "rndrizKT3MK1iimdxRdWabcF7Zg7AR5T4nud4EkHBof",  "decimals": 8},
    {"symbol": "HNT",       "mint": "hntyVP6YFm1Hg25TN9WGLqM12b8TQmcknKrdu1oxWux",  "decimals": 8},
    {"symbol": "KMNO",      "mint": "KMNo3nJsBXfcpJTVhZcXLW7RmTwTt4GVFE7suUBo9sS",  "decimals": 6},
    {"symbol": "PENGU",     "mint": "2zMMhcVQEXDtdE6vsFS7S7D5oUodfJHE8vd1gnBouauv",  "decimals": 6},
    {"symbol": "TRUMP",     "mint": "6p6xgHyF7AeE6TZkSmFsko444wqoP15icUSqi2jfGiPN",  "decimals": 6},
    {"symbol": "MELANIA",   "mint": "FUAfBo2jgks6gB4Z4LfZkqSZgzNucisEHqnNebaRxM1P",  "decimals": 6},
    {"symbol": "AI16Z",     "mint": "HeLp6NuQkmYB4pYWo2zYs22mESHXPQYzXbB8n4V98jwC",  "decimals": 9},
    {"symbol": "FARTCOIN",  "mint": "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump", "decimals": 6},
    {"symbol": "GRIFFAIN",  "mint": "KENJSUYLASHUMfHyy5o4Hp2FdNqZg1AsUPhfH2kYvEP",  "decimals": 6},
    {"symbol": "PNUT",      "mint": "2qEHjDLDLbuBgRYvsxhc5D6uDWAivNFZGan56P1tpump", "decimals": 6},
    {"symbol": "GOAT",      "mint": "CzLSujWBLFsSjncfkh59rUFqvafWcY5tzedWJSuypump",  "decimals": 6},
    {"symbol": "ACT",       "mint": "GJAFwWjJ3vnTsrQVabjBVK2TYB1YtRCQXRDfDgUnpump",  "decimals": 6},
    {"symbol": "MOODENG",   "mint": "ED5nyyWEzpPPiWimP8vYm7sD7TD3LAt3Q3gRTWHzPJBY",  "decimals": 6},
    {"symbol": "CHILLGUY",  "mint": "Df6yfrKC8kZE3KNkrHERKzAetSxbrWeniQfyJY4Jpump",  "decimals": 6},
    {"symbol": "SPX",       "mint": "J3NKxxXZcnNiMjKw9hYb2K4LUxgwB6t1FtPtQVsv3KFr", "decimals": 8},
    {"symbol": "ZEREBRO",   "mint": "8x5VqbHA8D7NkD52uNuS5nnt3PwA8pLD34ymskeSo2Wn", "decimals": 6},
    {"symbol": "ALCH",      "mint": "HKu2J2Fb1EbHxSE5MvCPBScMHtFfFrpNjucMcvgR62Rr", "decimals": 6},
    # Дополнительные Solana токены
    {"symbol": "JITO",      "mint": "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn",  "decimals": 9},
    {"symbol": "MSOL",      "mint": "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",  "decimals": 9},
    {"symbol": "ORCA",      "mint": "orcaEKTdK7LKz57vaAYr9QeNsVEPfiu6QeMU1kektZE",  "decimals": 6},
    {"symbol": "MNDE",      "mint": "MNDEFzGvMt87ueuHvVU9VcTqsAP5b3fTGPsHuuPA5ey",  "decimals": 9},
    {"symbol": "DRIFT",     "mint": "DriFtupJYLTosbwoN8koMbEYSx54aFAVLddWsbksjwg7",  "decimals": 6},
    {"symbol": "MOBILE",    "mint": "mb1eu7TzEc71KxDpsmsKoucSSuuo6KWC499aWgJZ85S",   "decimals": 6},
    {"symbol": "IOT",       "mint": "iotEVVZLEywoTn1QdwNPddxPWszn3zFhEot3MfL9fns",   "decimals": 6},
    {"symbol": "ZEUS",      "mint": "ZEUS1aR7aX8DFFJf5QjWj2ftDDdNTroMNGo8YoQm3Gq",   "decimals": 6},
    {"symbol": "STEP",      "mint": "StepAscQoEioFxxWGnh2sLBDFp9d8rvKz2Yp39iDpyT",   "decimals": 9},
    {"symbol": "SAMO",      "mint": "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU",  "decimals": 9},
    {"symbol": "PONKE",     "mint": "5z3EqYQo9HiCEs3R84RCDMu2n7anpDMxRhdK8PSWmrRC",  "decimals": 9},
    {"symbol": "MICHI",     "mint": "5mbK36SZ7J19An8jFochhQS4of8g6BwUjbeCSxBSoWdp",  "decimals": 6},
    {"symbol": "GIGA",      "mint": "63LfDmNb3MQ8mw9MtZ2To9bEA2M71kZUUGq5tiJxcqj9",  "decimals": 5},
    {"symbol": "LOCKIN",    "mint": "8Ki8DpuWNxu9VsS3kQbarsCWMcFGWkzzA8pUPto9zBd5",  "decimals": 9},
    {"symbol": "MANEKI",    "mint": "25p2BoNp2KGBKKaVyGCwAH7fhKRhUCBHE3RvGMJ5pSgj",  "decimals": 9},
    {"symbol": "CWIF",      "mint": "7atgF8KQo4wJrD5ATGX7t1V2zVvykPJbFfNeVf1v4Epu",  "decimals": 2},
    {"symbol": "BSOL",      "mint": "bSo13r4TkiE4KumL71LsHTPpL2euBYLFx6h9HP3piy1",   "decimals": 9},
    {"symbol": "GUAC",      "mint": "AZsHEMXd36Bj1EMNXhowJajpUXzrKcK57wW4ZGXVa7yR",  "decimals": 5},
    {"symbol": "NOS",       "mint": "nosXBVoaCTtYdLvKY6Csb4AC8JCdQKKAaWYtx2ZMoo7",   "decimals": 6},
    {"symbol": "MOTHER",    "mint": "3S8qX1MsMqRbiwKg2cQyx7nis1oHMgaCuc9c4VfvVdPN",   "decimals": 6},
    {"symbol": "RETARDIO",  "mint": "6ogzHhzdrQr9Pgv6hZ2MNze7UrzBMAFyBBWUYp1Fhitx",  "decimals": 6},
    {"symbol": "BEER",      "mint": "AujTJJ7aMS8LDo3bFknSA1LmUcZJXUGhNDEbacVmH1dM",  "decimals": 6},
]

# Быстрый lookup: symbol → {mint, decimals}
_SOLANA_HARDCODED_MAP: dict[str, dict] = {t["symbol"]: t for t in SOLANA_HARDCODED}


# ──────────────────────────────────────────────
# Вспомогательные функции
# ──────────────────────────────────────────────

def normalize_symbol(raw: str) -> str:
    """
    'BONKUSDT' → 'BONK', 'BONK_USDT' → 'BONK', '1000BONKUSDT' → '1000BONK'
    """
    s = raw.upper()
    s = re.sub(r'[_\-]?USDT$', '', s)
    return s


def _strip_multiplier(sym: str) -> str:
    """'1000BONK' → 'BONK', '10000BOME' → 'BOME'"""
    for prefix in ("10000", "1000"):
        if sym.startswith(prefix) and len(sym) > len(prefix):
            return sym[len(prefix):]
    return sym


def make_timeout(sec: float = config.REQUEST_TIMEOUT_SEC) -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(total=sec)


def _determine_chain(addresses: dict) -> str:
    """Backward-compat поле chain для старого кода."""
    has_sol = bool(addresses.get("solana"))
    has_evm = any(
        addresses.get(c) for c in ("ethereum", "arbitrum", "base", "bsc", "polygon")
    )
    if has_sol and has_evm:
        return "both"
    elif has_sol:
        return "solana"
    else:
        return "ethereum"


# ──────────────────────────────────────────────
# Шаг 1: Bybit — фьючерсы (linear perps)
# ──────────────────────────────────────────────

async def fetch_bybit_futures(session: aiohttp.ClientSession) -> dict[str, dict]:
    """Возвращает {norm_symbol: {symbol, has_futures:True, ...}}"""
    url = "https://api.bybit.com/v5/market/instruments-info"
    params = {"category": "linear", "limit": 1000}
    result: dict[str, dict] = {}
    cursor = None

    while True:
        if cursor:
            params["cursor"] = cursor
        try:
            async with session.get(url, params=params, timeout=make_timeout(20)) as resp:
                if resp.status != 200:
                    print(f"[Bybit futures] HTTP {resp.status}")
                    break
                data = await resp.json()
        except Exception as e:
            print(f"[Bybit futures] Ошибка: {e}")
            break

        for item in data.get("result", {}).get("list", []):
            sym = item.get("symbol", "")
            if not sym.endswith("USDT"):
                continue
            if item.get("contractType") != "LinearPerpetual":
                continue
            if item.get("status") != "Trading":
                continue

            norm = normalize_symbol(sym)
            lot = item.get("lotSizeFilter", {})
            lev = item.get("leverageFilter", {})
            result[norm] = {
                "symbol":        sym,
                "has_futures":   True,
                "has_spot":      False,
                "min_order_qty": lot.get("minOrderQty", ""),
                "max_leverage":  float(lev.get("maxLeverage", 0) or 0),
            }

        cursor = data.get("result", {}).get("nextPageCursor")
        if not cursor:
            break

    print(f"[Bybit futures] Найдено {len(result)} пар")
    return result


# ──────────────────────────────────────────────
# Шаг 2: Bybit — спот
# ──────────────────────────────────────────────

async def fetch_bybit_spot(session: aiohttp.ClientSession) -> dict[str, dict]:
    """Возвращает {norm_symbol: {symbol, has_futures:False, has_spot:True}}"""
    url = "https://api.bybit.com/v5/market/instruments-info"
    params = {"category": "spot", "limit": 1000}
    result: dict[str, dict] = {}
    cursor = None

    while True:
        if cursor:
            params["cursor"] = cursor
        try:
            async with session.get(url, params=params, timeout=make_timeout(20)) as resp:
                if resp.status != 200:
                    print(f"[Bybit spot] HTTP {resp.status}")
                    break
                data = await resp.json()
        except Exception as e:
            print(f"[Bybit spot] Ошибка: {e}")
            break

        for item in data.get("result", {}).get("list", []):
            sym = item.get("symbol", "")
            if not sym.endswith("USDT"):
                continue
            if item.get("quoteCoin", "") != "USDT":
                continue
            if item.get("status", "") != "Trading":
                continue

            norm = normalize_symbol(sym)
            result[norm] = {
                "symbol":      sym,
                "has_futures": False,
                "has_spot":    True,
            }

        cursor = data.get("result", {}).get("nextPageCursor")
        if not cursor:
            break

    print(f"[Bybit spot] Найдено {len(result)} пар")
    return result


# ──────────────────────────────────────────────
# Шаг 3: MEXC — фьючерсы + спот fallback
# ──────────────────────────────────────────────

async def fetch_mexc_futures(session: aiohttp.ClientSession) -> dict[str, dict]:
    """Возвращает {norm_symbol: {symbol, has_futures:True}}"""
    urls = [
        "https://contract.mexc.com/api/v1/contract/detail",
        "https://futures.mexc.com/api/v1/contract/detail",
    ]
    result: dict[str, dict] = {}

    for url in urls:
        try:
            async with session.get(url, timeout=make_timeout(20)) as resp:
                if resp.status != 200:
                    continue
                data = await resp.json()
        except Exception:
            continue

        for item in data.get("data", []):
            sym = item.get("symbol", "")
            if not sym.endswith("_USDT"):
                continue
            if item.get("state", 0) != 1:
                continue
            norm = normalize_symbol(sym)
            result[norm] = {"symbol": sym, "has_futures": True}

        if result:
            print(f"[MEXC futures] Найдено {len(result)} пар (url: {url})")
            return result

    print("[MEXC futures] Недоступен, пробуем спот...")
    return result


async def fetch_mexc_spot(session: aiohttp.ClientSession) -> dict[str, dict]:
    """MEXC спот через exchangeInfo."""
    url = "https://api.mexc.com/api/v3/exchangeInfo"
    result: dict[str, dict] = {}

    try:
        async with session.get(url, timeout=make_timeout(30)) as resp:
            if resp.status != 200:
                print(f"[MEXC spot] HTTP {resp.status}")
                return result
            data = await resp.json()
    except Exception as e:
        print(f"[MEXC spot] Ошибка: {e}")
        return result

    for item in data.get("symbols", []):
        sym = item.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        if item.get("status", "") != "TRADING":
            continue
        if item.get("quoteAsset", "") != "USDT":
            continue
        norm = normalize_symbol(sym)
        result[norm] = {"symbol": sym, "has_futures": False}

    print(f"[MEXC spot] Найдено {len(result)} пар")
    return result


# ──────────────────────────────────────────────
# Шаг 4: CoinGecko — адреса на ВСЕХ сетях за 1 запрос
# ──────────────────────────────────────────────

async def fetch_coingecko_platforms(
    session: aiohttp.ClientSession,
    target_symbols: set[str],
) -> dict[str, dict]:
    """
    GET /coins/list?include_platform=true
    Возвращает {norm_symbol: {"cg_id": ..., "addresses": {chain: addr}}}

    Сопоставление по символу: если несколько монет с одним символом — берём
    ту у которой больше платформ (наиболее широко торгуемую).
    """
    url = "https://api.coingecko.com/api/v3/coins/list"
    params = {"include_platform": "true"}

    print("[CG] Загрузка coins/list с платформами (может занять 5-15 сек)...")
    try:
        async with session.get(url, params=params, timeout=make_timeout(60)) as resp:
            if resp.status != 200:
                print(f"[CG] HTTP {resp.status}, пропускаем multi-chain адреса")
                return {}
            coins: list = await resp.json()
    except Exception as e:
        print(f"[CG] Ошибка: {e}")
        return {}

    print(f"[CG] Получено {len(coins)} монет")

    # symbol_upper → [(cg_id, platforms_dict), ...]
    symbol_map: dict[str, list] = {}
    for coin in coins:
        sym = coin.get("symbol", "").upper()
        if sym:
            if sym not in symbol_map:
                symbol_map[sym] = []
            symbol_map[sym].append((coin["id"], coin.get("platforms") or {}))

    result: dict[str, dict] = {}

    for norm_sym in target_symbols:
        # Для 1000x символов ищем базовый токен
        search_sym = _strip_multiplier(norm_sym)
        candidates = symbol_map.get(search_sym, [])
        if not candidates:
            continue

        # Лучший кандидат — больше всего платформ (= ликвиднее, известнее)
        best_cg_id, best_platforms = max(candidates, key=lambda x: len(x[1]))

        # Конвертируем CG platform names → DexScreener chainId
        addresses: dict[str, str] = {}
        for platform, addr in best_platforms.items():
            chain = PLATFORM_MAP.get(platform)
            if chain and addr:
                addresses[chain] = addr

        if addresses:
            result[norm_sym] = {
                "cg_id":     best_cg_id,
                "addresses": addresses,
            }

    print(f"[CG] Найдено адресов для {len(result)}/{len(target_symbols)} токенов")
    return result


# ──────────────────────────────────────────────
# Шаг 5: Solana через Jupiter (с fallback на хардкод)
# ──────────────────────────────────────────────

def _match_solana_symbol(
    sym: str,
    target_symbols: set[str],
    result: dict[str, dict],
    mint: str,
    decimals: int,
) -> None:
    norm = normalize_symbol(sym)
    matched = None
    if norm in target_symbols:
        matched = norm
    elif sym.upper() in target_symbols:
        matched = sym.upper()
    elif "1000" + norm in target_symbols:
        matched = "1000" + norm

    if matched and matched not in result:
        result[matched] = {"mint": mint, "decimals": decimals}


async def fetch_solana_tokens(
    session: aiohttp.ClientSession,
    target_symbols: set[str],
) -> dict[str, dict]:
    """
    Возвращает {norm_symbol: {mint, decimals}}.
    Стратегия: Jupiter Token List → fallback на хардкод.
    Хардкодные данные добавляются поверх Jupiter (надёжнее для мемкоинов).
    """
    result: dict[str, dict] = {}

    # Пробуем Jupiter
    for url in ["https://token.jup.ag/all", "https://tokens.jup.ag/tokens?tags=verified"]:
        try:
            print(f"[Solana] Пробуем Jupiter: {url}")
            async with session.get(url, timeout=make_timeout(20)) as resp:
                if resp.status != 200:
                    continue
                tokens_list = await resp.json()

            for token in (tokens_list if isinstance(tokens_list, list) else []):
                sym = token.get("symbol", "")
                _match_solana_symbol(
                    sym, target_symbols, result,
                    token.get("address", ""), token.get("decimals", 0),
                )

            if len(result) >= 5:
                print(f"[Solana] Jupiter: {len(result)} совпадений")
                break
        except Exception as e:
            print(f"[Solana] {url}: {e}")
            continue

    # Hardcoded всегда добавляется поверх (приоритет для известных адресов)
    hc_count = 0
    for token in SOLANA_HARDCODED:
        sym = token["symbol"]
        if sym in target_symbols:
            result[sym] = {"mint": token["mint"], "decimals": token["decimals"]}
            hc_count += 1
        # Также проверяем 1000x вариант
        k1000 = "1000" + sym
        if k1000 in target_symbols and k1000 not in result:
            result[k1000] = {"mint": token["mint"], "decimals": token["decimals"]}
            hc_count += 1

    print(f"[Solana] Итого: {len(result)} (из них {hc_count} из хардкода)")
    return result


# ──────────────────────────────────────────────
# Шаг 6: 1inch — Ethereum mainnet fallback
# ──────────────────────────────────────────────

async def fetch_oneinch_tokens(
    session: aiohttp.ClientSession,
    target_symbols: set[str],
) -> dict[str, dict]:
    """Возвращает {norm_symbol: {address, decimals}} для Ethereum mainnet."""
    url = "https://tokens.1inch.io/v1.2/1"
    result: dict[str, dict] = {}

    try:
        print("[1inch] Загружаем список токенов Ethereum...")
        async with session.get(url, timeout=make_timeout(30)) as resp:
            if resp.status != 200:
                print(f"[1inch] HTTP {resp.status}")
                return result
            tokens_map = await resp.json()
    except Exception as e:
        print(f"[1inch] Ошибка: {e}")
        return result

    for address, token in tokens_map.items():
        sym = token.get("symbol", "").upper()
        norm = normalize_symbol(sym)

        matched = None
        if norm in target_symbols:
            matched = norm
        elif sym in target_symbols:
            matched = sym
        elif "1000" + norm in target_symbols:
            matched = "1000" + norm

        if matched and matched not in result:
            result[matched] = {
                "address":  address.lower(),
                "decimals": token.get("decimals", 18),
            }

    print(f"[1inch] Найдено {len(result)} токенов Ethereum")
    return result


# ──────────────────────────────────────────────
# Шаг 7: Объёмы Bybit для фильтрации
# ──────────────────────────────────────────────

async def _fetch_bybit_tickers_volume(
    session: aiohttp.ClientSession,
    category: str,
) -> dict[str, float]:
    """Возвращает {bybit_symbol: turnover24h_usd}."""
    url = "https://api.bybit.com/v5/market/tickers"
    result: dict[str, float] = {}
    try:
        async with session.get(url, params={"category": category}, timeout=make_timeout(15)) as resp:
            if resp.status != 200:
                return result
            data = await resp.json()
    except Exception as e:
        print(f"[Bybit volumes/{category}] Ошибка: {e}")
        return result

    for item in data.get("result", {}).get("list", []):
        sym = item.get("symbol", "")
        try:
            result[sym] = float(item.get("turnover24h") or 0)
        except (ValueError, TypeError):
            result[sym] = 0.0
    return result


async def fetch_bybit_volumes(session: aiohttp.ClientSession) -> dict[str, float]:
    """Объёмы за 24ч: futures (linear) + spot. Futures имеют приоритет при совпадении символа."""
    spot_vols, linear_vols = await asyncio.gather(
        _fetch_bybit_tickers_volume(session, "spot"),
        _fetch_bybit_tickers_volume(session, "linear"),
    )
    return {**spot_vols, **linear_vols}   # linear перезаписывает spot при совпадении


# ──────────────────────────────────────────────
# Основная функция сборки
# ──────────────────────────────────────────────

async def build_token_list() -> None:
    connector = aiohttp.TCPConnector(limit=50)
    async with aiohttp.ClientSession(connector=connector) as session:

        # ── CEX: Bybit фьючерсы + спот + MEXC ────────────────────────
        bybit_futures_map, bybit_spot_map, mexc_futures_map = await asyncio.gather(
            fetch_bybit_futures(session),
            fetch_bybit_spot(session),
            fetch_mexc_futures(session),
        )

        # MEXC: если фьючерсы пусты → спот
        if len(mexc_futures_map) < 10:
            mexc_map = await fetch_mexc_spot(session)
        else:
            mexc_map = mexc_futures_map

        # Объединяем Bybit: спот-база, фьючерсы добавляют has_futures=True
        bybit_map: dict[str, dict] = {}
        for sym, info in bybit_spot_map.items():
            bybit_map[sym] = dict(info)     # has_futures=False, has_spot=True
        for sym, info in bybit_futures_map.items():
            if sym in bybit_map:
                bybit_map[sym]["has_futures"] = True
                # Сохраняем futures symbol (нужен для WebSocket)
                bybit_map[sym]["symbol"]      = info["symbol"]
                bybit_map[sym]["max_leverage"] = info.get("max_leverage", 0)
                bybit_map[sym]["min_order_qty"] = info.get("min_order_qty", "")
            else:
                bybit_map[sym] = dict(info)  # has_futures=True, has_spot=False

        all_cex_symbols: set[str] = set(bybit_map.keys()) | set(mexc_map.keys())
        print(f"\n[Builder] Всего CEX символов: {len(all_cex_symbols)}")
        print(f"          Bybit фьючерсы: {len(bybit_futures_map)} | спот: {len(bybit_spot_map)} | MEXC: {len(mexc_map)}")

        # ── DEX адреса + объёмы (параллельно) ────────────────────────
        cg_data, solana_tokens, oneinch_map, all_volumes = await asyncio.gather(
            fetch_coingecko_platforms(session, all_cex_symbols),
            fetch_solana_tokens(session, all_cex_symbols),
            fetch_oneinch_tokens(session, all_cex_symbols),
            fetch_bybit_volumes(session),
        )

    # ── Сборка финального списка ────────────────────────────────────
    tokens: list[dict] = []

    for norm_sym in sorted(all_cex_symbols):

        # 1. Строим словарь адресов
        addresses: dict[str, str] = {}

        # Из CoinGecko (все цепочки кроме Solana — CG надёжен для EVM)
        cg_info  = cg_data.get(norm_sym, {})
        cg_addrs = cg_info.get("addresses", {})
        for chain, addr in cg_addrs.items():
            if chain != "solana" and addr:   # Solana заменим хардкодом ниже
                addresses[chain] = addr

        # Ethereum L1 через 1inch (надёжнее CG для ETH mainnet)
        eth_info = oneinch_map.get(norm_sym)
        if eth_info:
            addresses["ethereum"] = eth_info["address"]

        # Solana через хардкод / Jupiter (самый надёжный источник)
        sol_info = solana_tokens.get(norm_sym)
        if sol_info:
            addresses["solana"] = sol_info["mint"]

        if not addresses:
            continue

        # 2. Фильтр по объёму
        bybit_info = bybit_map.get(norm_sym)
        if bybit_info:
            bybit_sym = bybit_info["symbol"]
            vol = all_volumes.get(bybit_sym, 0)

            if bybit_info.get("has_futures"):
                # Для фьючерсных токенов: строгий фильтр
                if vol < config.MIN_CEX_VOLUME_24H:
                    continue
            else:
                # Для спот-only: мягкий фильтр (в 10 раз мягче)
                if vol < config.MIN_CEX_VOLUME_24H / 10:
                    continue

        # 3. cex_multiplier для 1000x токенов
        if norm_sym.startswith("10000"):
            cex_multiplier = 10000
        elif norm_sym.startswith("1000"):
            cex_multiplier = 1000
        else:
            cex_multiplier = 1

        # 4. Backward-compat поля
        sol_mint    = addresses.get("solana")
        sol_dec     = (sol_info or {}).get("decimals") if sol_info else None
        eth_addr    = addresses.get("ethereum")
        eth_dec     = eth_info.get("decimals") if eth_info else (cg_addrs and 18 or None)

        token: dict = {
            "symbol":             norm_sym,
            "cex_multiplier":     cex_multiplier,
            "coingecko_id":       cg_info.get("cg_id"),
            # Новый формат — адреса на всех сетях
            "addresses":          addresses,
            # Backward-compat поля (используются dex_scanner, jupiter_scanner)
            "chain":              _determine_chain(addresses),
            "solana_mint":        sol_mint,
            "solana_decimals":    sol_dec,
            "ethereum_address":   eth_addr,
            "ethereum_decimals":  eth_dec if eth_dec is not None else 18,
            "cex":                {},
        }

        if bybit_info:
            token["cex"]["bybit"] = bybit_info

        mexc_info = mexc_map.get(norm_sym)
        if mexc_info:
            token["cex"]["mexc"] = mexc_info

        tokens.append(token)

    # ── Ограничение и сортировка по объёму ─────────────────────────
    def _sort_key(t: dict) -> float:
        bybit = t["cex"].get("bybit", {})
        sym   = bybit.get("symbol", "")
        return all_volumes.get(sym, 0)

    tokens.sort(key=_sort_key, reverse=True)

    if len(tokens) > config.MAX_TOKENS:
        tokens = tokens[:config.MAX_TOKENS]

    # ── Сохранение ─────────────────────────────────────────────────
    output = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total":      len(tokens),
        "tokens":     tokens,
    }

    with open(config.TOKENS_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    # ── Статистика ─────────────────────────────────────────────────
    sol_count  = sum(1 for t in tokens if t["addresses"].get("solana"))
    eth_count  = sum(1 for t in tokens if t["addresses"].get("ethereum"))
    arb_count  = sum(1 for t in tokens if t["addresses"].get("arbitrum"))
    base_count = sum(1 for t in tokens if t["addresses"].get("base"))
    bsc_count  = sum(1 for t in tokens if t["addresses"].get("bsc"))
    bybit_fut  = sum(1 for t in tokens if t["cex"].get("bybit", {}).get("has_futures"))
    bybit_spot = sum(1 for t in tokens if t["cex"].get("bybit", {}).get("has_spot"))
    mexc_count = sum(1 for t in tokens if "mexc" in t["cex"])
    mult_count = sum(1 for t in tokens if t["cex_multiplier"] > 1)
    chains_per = sum(len(t["addresses"]) for t in tokens) / max(len(tokens), 1)

    print(f"\n{'='*55}")
    print(f"✅ Найдено {len(tokens)} токенов с DEX + CEX ликвидностью")
    print(f"   DEX адреса:")
    print(f"     Solana:   {sol_count}")
    print(f"     Ethereum: {eth_count}")
    print(f"     Arbitrum: {arb_count}")
    print(f"     Base:     {base_count}")
    print(f"     BSC:      {bsc_count}")
    print(f"   Avg сетей на токен: {chains_per:.1f}")
    print(f"   CEX:")
    print(f"     Bybit futures: {bybit_fut}")
    print(f"     Bybit spot:    {bybit_spot}")
    print(f"     MEXC:          {mexc_count}")
    print(f"   С множителем:  {mult_count} (1000x токены)")
    print(f"   Сохранено в:   {config.TOKENS_FILE}")
    print(f"{'='*55}\n")


if __name__ == "__main__":
    asyncio.run(build_token_list())
