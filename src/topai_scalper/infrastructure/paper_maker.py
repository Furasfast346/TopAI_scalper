from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from time import monotonic
from types import SimpleNamespace

from topai_scalper.config import Settings
from topai_scalper.domain.market import OrderBook, TradePrint
from topai_scalper.domain.trading import Signal
from topai_scalper.infrastructure.sqlite_store import SQLiteStore

D = Decimal


@dataclass(slots=True)
class PendingMakerOrder:
    db_id: int
    signal: Signal
    quote_price: Decimal
    total_qty: Decimal
    remaining_qty: Decimal
    queue_initial: Decimal
    queue_remaining: Decimal
    created_monotonic: float
    expires_monotonic: float
    filled_qty: Decimal = D("0")


@dataclass(slots=True, frozen=True)
class MakerFill:
    signal: Signal
    qty: Decimal
    price: Decimal
    is_first_fill: bool
    order_id: int


class PaperMakerExecutor:
    """Conservative simulated post-only execution using public trades as queue flow.

    It does not send orders to Bybit. The model starts behind visible BBO size,
    only fills against eligible aggressive public prints, and cancels if the quote
    would become marketable or its TTL expires. Hidden liquidity and exchange queue
    priority are unknowable, so these fills remain an approximation.
    """

    def __init__(self, settings: Settings, store: SQLiteStore):
        self.settings = settings
        self.store = store
        self.pending: dict[str, PendingMakerOrder] = {}
        self.created = 0
        self.filled_orders = 0
        self.partial_orders = 0
        self.cancelled = 0
        self.expired = 0
        self._seen_trade_ids: set[tuple[str, str]] = set()
        self._trade_id_order: deque[tuple[float, tuple[str, str]]] = deque()

    def has_pending(self, symbol: str) -> bool:
        return symbol in self.pending

    def submit(self, book: OrderBook, signal: Signal, qty: Decimal,
               now: float | None = None) -> int | None:
        current = monotonic() if now is None else now
        if not book.valid or book.mid is None or qty <= 0 or signal.symbol in self.pending:
            return None
        if signal.side == "long":
            quote = book.best_bid
            visible = book.bids.get(quote, D("0")) if quote is not None else D("0")
        else:
            quote = book.best_ask
            visible = book.asks.get(quote, D("0")) if quote is not None else D("0")
        if quote is None or visible <= 0:
            return None
        if book.best_bid is None or book.best_ask is None or book.best_bid >= book.best_ask:
            return None
        queue_ahead = visible * D(str(self.settings.paper_maker_queue_multiplier))
        ttl = self.settings.paper_maker_order_ttl_s
        created_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        db_id = self.store.create_paper_limit_order(
            created_at=created_at, symbol=signal.symbol, side=signal.side,
            quote_price=quote, qty=qty, queue_ahead=queue_ahead,
            ttl_s=ttl, mode=signal.mode, score=signal.score,
        )
        self.pending[signal.symbol] = PendingMakerOrder(
            db_id=db_id, signal=signal, quote_price=quote,
            total_qty=qty, remaining_qty=qty,
            queue_initial=queue_ahead, queue_remaining=queue_ahead,
            created_monotonic=current, expires_monotonic=current + ttl,
        )
        self.created += 1
        return db_id

    def on_trade(self, trade: TradePrint, now: float | None = None) -> list[MakerFill]:
        current = monotonic() if now is None else now
        if trade.trade_id:
            cutoff = current - 120.0
            while self._trade_id_order and self._trade_id_order[0][0] < cutoff:
                _, old_key = self._trade_id_order.popleft()
                self._seen_trade_ids.discard(old_key)
            key = (trade.symbol, trade.trade_id)
            if key in self._seen_trade_ids:
                return []
            self._seen_trade_ids.add(key)
            self._trade_id_order.append((current, key))

        order = self.pending.get(trade.symbol)
        if order is None:
            return []
        if current >= order.expires_monotonic:
            self._cancel(order, "expired")
            return []
        eligible = (
            (order.signal.side == "long" and trade.side == "Sell" and trade.price <= order.quote_price)
            or (order.signal.side == "short" and trade.side == "Buy" and trade.price >= order.quote_price)
        )
        if not eligible or trade.qty <= 0:
            return []

        volume = trade.qty
        consumed = min(order.queue_remaining, volume)
        order.queue_remaining -= consumed
        volume -= consumed
        fills: list[MakerFill] = []
        if volume > 0 and order.remaining_qty > 0:
            fill_qty = min(order.remaining_qty, volume)
            if fill_qty > 0:
                first = order.filled_qty == 0
                order.remaining_qty -= fill_qty
                order.filled_qty += fill_qty
                status = "filled" if order.remaining_qty <= 0 else "partial"
                self.store.update_paper_limit_order(
                    order.db_id, status=status, filled_qty=order.filled_qty,
                    queue_ahead_remaining=order.queue_remaining,
                )
                fills.append(MakerFill(order.signal, fill_qty, order.quote_price, first, order.db_id))
                if order.remaining_qty <= 0:
                    self.pending.pop(trade.symbol, None)
                    self.filled_orders += 1
                elif status == "partial":
                    self.partial_orders += 1
        else:
            self.store.update_paper_limit_order(
                order.db_id, status="pending", filled_qty=order.filled_qty,
                queue_ahead_remaining=order.queue_remaining,
            )
        return fills

    def on_book(self, book: OrderBook, now: float | None = None) -> str | None:
        current = monotonic() if now is None else now
        order = self.pending.get(book.symbol)
        if order is None:
            return None
        if current >= order.expires_monotonic:
            self._cancel(order, "expired")
            return "expired"
        if not book.valid or book.best_bid is None or book.best_ask is None:
            self._cancel(order, "book_invalidated")
            return "book_invalidated"
        crossed = (
            (order.signal.side == "long" and book.best_ask <= order.quote_price)
            or (order.signal.side == "short" and book.best_bid >= order.quote_price)
        )
        if crossed:
            self._cancel(order, "would_be_marketable")
            return "would_be_marketable"
        return None

    def _cancel(self, order: PendingMakerOrder, reason: str) -> None:
        status = "expired" if reason == "expired" else reason
        self.store.update_paper_limit_order(
            order.db_id, status=status, filled_qty=order.filled_qty,
            queue_ahead_remaining=order.queue_remaining,
        )
        self.pending.pop(order.signal.symbol, None)
        if reason == "expired":
            self.expired += 1
        else:
            self.cancelled += 1

    def reservations(self) -> dict[str, SimpleNamespace]:
        """Expose unfilled open quantity to portfolio-risk sizing and limits."""
        return {
            f"__pending__{symbol}": SimpleNamespace(
                side=order.signal.side, qty=order.remaining_qty, entry_price=order.quote_price,
            )
            for symbol, order in self.pending.items() if order.remaining_qty > 0
        }

    def cancel_all(self, reason: str = "session_end") -> int:
        count = len(self.pending)
        for order in list(self.pending.values()):
            self._cancel(order, reason)
        return count

    def summary(self) -> str:
        return (
            f"PAPER_MAKER created={self.created} full_fills={self.filled_orders} "
            f"partial_fills={self.partial_orders} expired={self.expired} "
            f"cancelled={self.cancelled} pending={len(self.pending)}"
        )
