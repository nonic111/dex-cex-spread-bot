"""
Получает цены с Bybit через WebSocket (реальное время).
Поддерживает автоматический reconnect и heartbeat.
"""

import asyncio
import json
import time
import logging
from typing import Optional, TypedDict

import aiohttp

import config

logger = logging.getLogger(__name__)


class TickerData(TypedDict):
    price: float
    volume_24h: float
    funding_rate: float
    bid: float
    ask: float
    updated_at: float  # unix timestamp


_SPOT_REFRESH_INTERVAL = 30   # секунд между REST обновлениями спот цен


class BybitScanner:
    """
    Сканер цен Bybit.
    - Фьючерсные символы (has_futures=True): WebSocket linear stream (real-time)
    - Спот-only символы (has_spot=True, has_futures=False): REST /market/tickers?category=spot
      обновляется каждые 30 сек фоновой задачей
    """

    WS_URL     = "wss://stream.bybit.com/v5/public/linear"
    REST_URL   = "https://api.bybit.com/v5/market/tickers"
    SUBSCRIBE_BATCH = 10  # Bybit рекомендует ≤10 топиков за одно сообщение

    def __init__(self, session: aiohttp.ClientSession):
        self._session    = session
        self.prices: dict[str, TickerData] = {}
        self._symbols:       list[str] = []   # futures (WS)
        self._spot_symbols:  list[str] = []   # spot-only (REST)
        self._ws_task:   Optional[asyncio.Task] = None
        self._spot_task: Optional[asyncio.Task] = None
        self._running    = False

    # ──────────────────────────────────────────
    # Публичный API
    # ──────────────────────────────────────────

    async def start(
        self,
        futures_symbols: list[str],
        spot_symbols: list[str] | None = None,
    ) -> None:
        """
        Запустить сканер.
        futures_symbols: символы с фьючерсами (BTCUSDT, ETHUSDT...) → WebSocket
        spot_symbols:    спот-only символы (BONKUSDT, SHIBUSDT...) → REST каждые 30 сек
        """
        self._symbols      = list(futures_symbols)
        self._spot_symbols = list(spot_symbols or [])
        self._running      = True

        # Futures: REST snapshot для первого цикла
        await self._fetch_rest_snapshot()

        # Spot: первичный REST snapshot
        if self._spot_symbols:
            await self._fetch_spot_snapshot()
            logger.info("[Bybit Spot] %d спот-only символов", len(self._spot_symbols))

        # Futures WebSocket
        self._ws_task = asyncio.create_task(self._ws_loop(), name="bybit_ws")

        # Spot: фоновое обновление каждые 30 сек
        if self._spot_symbols:
            self._spot_task = asyncio.create_task(
                self._spot_refresh_loop(), name="bybit_spot_rest"
            )

    async def stop(self) -> None:
        self._running = False
        for task in [self._ws_task, self._spot_task]:
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    def get_prices(self) -> dict[str, float]:
        """Вернуть текущие цены из кэша."""
        return {sym: data["price"] for sym, data in self.prices.items()}

    def get_ticker(self, symbol: str) -> Optional[TickerData]:
        """Вернуть полные данные тикера."""
        return self.prices.get(symbol)

    # ──────────────────────────────────────────
    # REST snapshot (первичное заполнение кэша)
    # ──────────────────────────────────────────

    async def _fetch_rest_snapshot(self) -> None:
        """Получить futures тикеры через REST (linear) для начального заполнения кэша."""
        try:
            async with self._session.get(
                self.REST_URL,
                params={"category": "linear"},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status != 200:
                    return
                data = await resp.json()
        except Exception as e:
            logger.warning("[Bybit REST] Ошибка snapshot: %s", e)
            return

        sym_set = set(self._symbols)
        for item in data.get("result", {}).get("list", []):
            sym = item.get("symbol", "")
            if sym in sym_set:
                self._parse_ticker(sym, item)

        logger.info("[Bybit REST] Загружено %d futures тикеров", len(self.prices))

    async def _fetch_spot_snapshot(self) -> None:
        """Получить спот тикеры через REST. Не перезаписывает futures цены."""
        if not self._spot_symbols:
            return
        try:
            async with self._session.get(
                self.REST_URL,
                params={"category": "spot"},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status != 200:
                    logger.warning("[Bybit Spot REST] HTTP %d", resp.status)
                    return
                data = await resp.json()
        except Exception as e:
            logger.warning("[Bybit Spot REST] Ошибка: %s", e)
            return

        futures_set = set(self._symbols)
        spot_set    = set(self._spot_symbols)
        count = 0
        for item in data.get("result", {}).get("list", []):
            sym = item.get("symbol", "")
            # Обновляем только спот-only символы (не трогаем futures цены из WS)
            if sym in spot_set and sym not in futures_set:
                self._parse_ticker(sym, item)
                count += 1

        logger.info("[Bybit Spot REST] Обновлено %d спот тикеров", count)

    async def _spot_refresh_loop(self) -> None:
        """Периодически обновлять спот цены через REST."""
        while self._running:
            await asyncio.sleep(_SPOT_REFRESH_INTERVAL)
            if self._running:
                await self._fetch_spot_snapshot()

    # ──────────────────────────────────────────
    # WebSocket цикл
    # ──────────────────────────────────────────

    async def _ws_loop(self) -> None:
        """Основной цикл WebSocket с reconnect."""
        while self._running:
            try:
                await self._ws_connect()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[Bybit WS] Разрыв соединения: {e}")

            if self._running:
                logger.info(f"[Bybit WS] Reconnect через {config.WS_RECONNECT_DELAY_SEC} сек...")
                await asyncio.sleep(config.WS_RECONNECT_DELAY_SEC)

    async def _ws_connect(self) -> None:
        """Открыть WebSocket и слушать сообщения."""
        timeout = aiohttp.ClientTimeout(total=None, connect=10)
        async with self._session.ws_connect(
            self.WS_URL,
            timeout=timeout,
            heartbeat=config.WS_HEARTBEAT_INTERVAL_SEC,
        ) as ws:
            logger.info("[Bybit WS] Подключено")

            # Подписаться батчами
            await self._subscribe(ws)

            last_pong = time.time()

            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await self._handle_message(msg.data)
                    last_pong = time.time()

                elif msg.type == aiohttp.WSMsgType.PING:
                    await ws.pong(msg.data)

                elif msg.type == aiohttp.WSMsgType.PONG:
                    last_pong = time.time()

                elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    logger.warning(f"[Bybit WS] {msg.type.name}")
                    break

                # Если давно нет данных — переподключиться
                if time.time() - last_pong > 60:
                    logger.warning("[Bybit WS] Timeout, переподключение")
                    break

    async def _subscribe(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Отправить subscribe-сообщения батчами."""
        topics = [f"tickers.{sym}" for sym in self._symbols]

        for i in range(0, len(topics), self.SUBSCRIBE_BATCH):
            batch = topics[i : i + self.SUBSCRIBE_BATCH]
            await ws.send_json({"op": "subscribe", "args": batch})
            await asyncio.sleep(0.1)  # небольшая пауза между батчами

        logger.info(f"[Bybit WS] Подписано на {len(topics)} тикеров")

    async def _handle_message(self, raw: str) -> None:
        """Разобрать входящее WebSocket сообщение."""
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return

        # Ping от биржи
        if msg.get("op") == "ping":
            return

        # Ответ на subscribe
        if "op" in msg:
            if not msg.get("success", True):
                logger.warning(f"[Bybit WS] Subscribe error: {msg}")
            return

        topic = msg.get("topic", "")
        if not topic.startswith("tickers."):
            return

        symbol = topic[len("tickers."):]
        data = msg.get("data", {})
        self._parse_ticker(symbol, data)

    def _parse_ticker(self, symbol: str, data: dict) -> None:
        """Разобрать данные тикера и обновить кэш."""
        try:
            price = float(data.get("lastPrice") or 0)
            if price <= 0:
                return

            self.prices[symbol] = TickerData(
                price=price,
                volume_24h=float(data.get("volume24h") or data.get("turnover24h") or 0),
                funding_rate=float(data.get("fundingRate") or 0),
                bid=float(data.get("bid1Price") or price),
                ask=float(data.get("ask1Price") or price),
                updated_at=time.time(),
            )
        except (ValueError, TypeError):
            pass
