from __future__ import annotations

import asyncio
import json
import logging
import random
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Any, AsyncIterator

import aiohttp

from topai_scalper.domain.market import OrderBook, TradePrint

log = logging.getLogger(__name__)


class BybitPublicFeed:
    """Public V5 WebSocket adapter. It contains no authenticated/private endpoints."""

    def __init__(self, symbols: tuple[str, ...], category: str = "linear", depth: int = 50,
                 reconnect_min_s: float = 1.0, reconnect_max_s: float = 30.0):
        if category not in {"spot", "linear", "inverse"}:
            raise ValueError("category must be spot, linear or inverse")
        self.symbols, self.category, self.depth = symbols, category, depth
        self.reconnect_min_s, self.reconnect_max_s = reconnect_min_s, reconnect_max_s
        self.books = {symbol: OrderBook(symbol) for symbol in symbols}
        self.stopping = False
        self.connected = False
        self.connection_attempts = 0
        self.successful_connections = 0
        self.reconnects = 0
        self.text_messages = 0
        self.last_message_at: float | None = None
        self.last_error: str | None = None
        self.subscription_acknowledged = False
        self.subscription_error: str | None = None
        self.subscription_acks_received = 0
        self.subscription_acks_expected = 0
        self.snapshots_received: dict[str, int] = {symbol: 0 for symbol in symbols}
        self.deltas_received: dict[str, int] = {symbol: 0 for symbol in symbols}
        self.book_resets: dict[str, int] = {symbol: 0 for symbol in symbols}

    async def stop(self) -> None:
        self.stopping = True

    @staticmethod
    def topic_batches(symbols: tuple[str, ...], category: str = "linear", depth: int = 50,
                      batch_size: int = 10) -> tuple[tuple[str, ...], ...]:
        """Build conservative subscription batches for multi-symbol public feeds."""
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        topics = [f"orderbook.{depth}.{symbol}" for symbol in symbols]
        topics.extend(f"publicTrade.{symbol}" for symbol in symbols)
        return tuple(tuple(topics[index:index + batch_size])
                     for index in range(0, len(topics), batch_size))

    def health(self) -> dict[str, Any]:
        now = monotonic()
        return {
            "connected": self.connected, "attempts": self.connection_attempts,
            "successes": self.successful_connections, "reconnects": self.reconnects,
            "messages": self.text_messages,
            "message_age_s": None if self.last_message_at is None else max(0.0, now - self.last_message_at),
            "last_error": self.last_error,
            "subscription_acknowledged": self.subscription_acknowledged,
            "subscription_error": self.subscription_error,
            "subscription_acks_received": self.subscription_acks_received,
            "subscription_acks_expected": self.subscription_acks_expected,
            "book_age_s": {
                symbol: (None if not book.received_at else max(0.0, now - book.received_at))
                for symbol, book in self.books.items()
            },
            "snapshots_received": dict(self.snapshots_received),
            "deltas_received": dict(self.deltas_received),
            "book_resets": dict(self.book_resets),
        }

    async def events(self) -> AsyncIterator[tuple[str, Any]]:
        delay = self.reconnect_min_s
        url = f"wss://stream.bybit.com/v5/public/{self.category}"
        while not self.stopping:
            self.connection_attempts += 1
            try:
                timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=None)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.ws_connect(url, heartbeat=None, receive_timeout=45,
                                                  max_msg_size=4 * 1024 * 1024) as ws:
                        self.connected = True
                        self.successful_connections += 1
                        self.last_error = None
                        self.subscription_acknowledged = False
                        self.subscription_error = None
                        for book in self.books.values():
                            book.valid = False
                        # Keep each command to 10 topics. With 23 symbols this
                        # creates five independently acknowledged requests (46 topics).
                        chunks = self.topic_batches(self.symbols, self.category, self.depth, 10)
                        topic_count = sum(len(chunk) for chunk in chunks)
                        self.subscription_acks_expected = len(chunks)
                        self.subscription_acks_received = 0
                        for chunk_index, chunk in enumerate(chunks):
                            await ws.send_json({
                                "op": "subscribe", "req_id": f"topai-sub-{chunk_index}", "args": chunk
                            })
                        log.info("Bybit public feed connected; subscription requests=%d topics=%d symbols=%d",
                                 len(chunks), topic_count, len(self.symbols))
                        delay = self.reconnect_min_s
                        connected_at = monotonic()
                        seen_books_this_connection: set[str] = set()
                        ping_task = asyncio.create_task(self._application_heartbeat(ws), name="bybit-json-heartbeat")
                        try:
                            async for message in ws:
                                if message.type == aiohttp.WSMsgType.TEXT:
                                    self.last_message_at = monotonic()
                                    self.text_messages += 1
                                    try:
                                        payload = json.loads(message.data)
                                        # Bybit documents u=1 as a replacement snapshot after
                                        # an orderbook-service restart. Fail fast on rejected
                                        # subscriptions instead of silently running trade-only.
                                        if payload.get("op") == "subscribe":
                                            response_data = payload.get("data") or {}
                                            failed_topics = response_data.get("failTopics") or []
                                            if payload.get("success") is True and not failed_topics:
                                                self.subscription_acks_received += 1
                                                self.subscription_acknowledged = (
                                                    self.subscription_acks_received >= self.subscription_acks_expected
                                                )
                                                log.info("Bybit subscription ack %d/%d: %s",
                                                         self.subscription_acks_received, self.subscription_acks_expected,
                                                         payload.get("conn_id", ""))
                                            else:
                                                self.subscription_error = str(
                                                    payload.get("ret_msg") or failed_topics or payload
                                                )
                                                raise ConnectionError(f"Bybit subscription rejected: {self.subscription_error}")
                                        for event in self.process_message(payload):
                                            if event[0] == "book":
                                                seen_books_this_connection.add(event[1].symbol)
                                            yield event
                                        # Every connection must re-seed every local book.
                                        # Lifetime counters cannot be used here: after reconnect,
                                        # old snapshots must not hide a missing new snapshot.
                                        if monotonic() - connected_at > 15:
                                            if not self.subscription_acknowledged:
                                                raise ConnectionError(
                                                    f"Bybit subscription acknowledgements incomplete: "
                                                    f"{self.subscription_acks_received}/{self.subscription_acks_expected}"
                                                )
                                            missing = sorted(set(self.symbols) - seen_books_this_connection)
                                            if missing:
                                                raise ConnectionError("No initial orderbook snapshot for: " + ",".join(missing))
                                    except (ValueError, KeyError, TypeError, InvalidOperation) as exc:
                                        log.warning("Ignoring malformed Bybit message: %s", exc)
                                elif message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                    raise ConnectionError(f"WebSocket closed ({message.type})")
                        finally:
                            ping_task.cancel()
                            await asyncio.gather(ping_task, return_exceptions=True)
                self.connected = False
                if not self.stopping:
                    raise ConnectionError("WebSocket stream ended unexpectedly")
            except asyncio.CancelledError:
                self.connected = False
                raise
            except Exception as exc:
                self.connected = False
                self.reconnects += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
                for book in self.books.values():
                    book.valid = False
                log.warning("Bybit feed disconnected: %s; retry in %.1fs", exc, delay)
                await asyncio.sleep(delay + random.uniform(0, delay * 0.2))
                delay = min(self.reconnect_max_s, max(self.reconnect_min_s, delay * 2))

    async def _application_heartbeat(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Bybit requires an application-level JSON ping, not only WS control pings."""
        while not self.stopping and not ws.closed:
            await asyncio.sleep(20)
            await ws.send_json({"op": "ping"})

    def process_message(self, payload: dict[str, Any]) -> list[tuple[str, Any]]:
        topic = payload.get("topic", "")
        if topic.startswith("orderbook."):
            return self._process_book(payload)
        if topic.startswith("publicTrade."):
            result: list[tuple[str, Any]] = []
            for item in payload.get("data", []):
                result.append(("trade", TradePrint(
                    symbol=str(item["s"]), side=item["S"], price=Decimal(str(item["p"])),
                    qty=Decimal(str(item["v"])), timestamp_ms=int(item["T"]),
                    trade_id=str(item.get("i", "")),
                    received_monotonic_ms=int(monotonic() * 1000),
                )))
            return result
        return []

    def _process_book(self, payload: dict[str, Any]) -> list[tuple[str, Any]]:
        topic_parts = payload.get("topic", "").split(".")
        if len(topic_parts) != 3:
            return []
        symbol = topic_parts[2]
        book = self.books.get(symbol)
        if book is None:
            return []
        data = payload.get("data") or {}
        kind = payload.get("type")
        update_id = int(data.get("u", 0))
        sequence = int(data["seq"]) if data.get("seq") is not None else None

        # Bybit V5 docs: u=1 is a replacement snapshot after an orderbook service
        # restart. Some streams may deliver it as a delta-typed reset message. Never
        # invalidate and wait indefinitely for another snapshot: rebuild from b/a now.
        is_replacement_snapshot = kind == "snapshot" or update_id == 1
        if is_replacement_snapshot:
            was_valid = book.valid
            book.bids = self._parse_levels(data.get("b", []))
            book.asks = self._parse_levels(data.get("a", []))
            book.update_id = update_id
            book.sequence = sequence
            # `ts` is generated by the Bybit system; `cts` is matching-engine time
            # and is the timestamp comparable to publicTrade `T`.
            book.exchange_ts_ms = int(payload.get("cts") or payload.get("ts") or 0) or None
            book.received_at = monotonic()
            book.valid = self._sane(book)
            if book.valid:
                self.snapshots_received[symbol] += 1
                if update_id == 1:
                    self.book_resets[symbol] += 1
                    log.warning("Bybit orderbook service reset snapshot applied: symbol=%s", symbol)
                return [("book", book)]
            return []

        if kind != "delta" or not book.valid:
            return []
        if book.update_id is not None and update_id <= book.update_id:
            # Duplicate/out-of-order deltas are ignored instead of corrupting a good book.
            return []
        self._apply_levels(book.bids, data.get("b", []))
        self._apply_levels(book.asks, data.get("a", []))
        book.update_id = update_id
        book.sequence = sequence
        # Align order-book event time with trade `T` using matching-engine `cts`.
        book.exchange_ts_ms = int(payload.get("cts") or payload.get("ts") or 0) or None
        book.received_at = monotonic()
        book.valid = self._sane(book)
        if book.valid:
            self.deltas_received[symbol] += 1
            return [("book", book)]
        raise ConnectionError(
            f"Order book integrity failure after delta: {symbol} u={update_id}; resync required"
        )

    @staticmethod
    def _parse_levels(rows: list[list[str]]) -> dict[Decimal, Decimal]:
        result: dict[Decimal, Decimal] = {}
        for price_raw, qty_raw in rows:
            price, qty = Decimal(str(price_raw)), Decimal(str(qty_raw))
            if price > 0 and qty > 0:
                result[price] = qty
        return result

    @staticmethod
    def _apply_levels(target: dict[Decimal, Decimal], rows: list[list[str]]) -> None:
        for price_raw, qty_raw in rows:
            price, qty = Decimal(str(price_raw)), Decimal(str(qty_raw))
            if qty == 0:
                target.pop(price, None)
            elif price > 0 and qty > 0:
                target[price] = qty

    @staticmethod
    def _sane(book: OrderBook) -> bool:
        return bool(book.bids and book.asks and book.best_bid and book.best_ask and book.best_bid < book.best_ask)
