from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from time import monotonic

from topai_scalper.config import Settings
from topai_scalper.domain.market import OrderBook, TradePrint
from topai_scalper.domain.trading import Signal
from topai_scalper.infrastructure.sqlite_store import SQLiteStore

D = Decimal
MARKOUT_HORIZONS = (5, 15, 30, 60)


@dataclass(slots=True)
class ShadowPostOnlyOrder:
    db_id: int
    symbol: str
    side: str
    quote_price: Decimal
    qty: Decimal
    queue_initial: Decimal
    queue_remaining: Decimal
    created_monotonic: float
    expires_monotonic: float
    filled_qty: Decimal = D("0")
    filled_monotonic: float | None = None
    status: str = "pending"
    markouts: dict[int, float] = field(default_factory=dict)


class PostOnlyResearch:
    """Counterfactual Post-Only queue/markout study. It never sends exchange orders."""

    def __init__(self, settings: Settings, store: SQLiteStore):
        self.settings = settings
        self.store = store
        self.pending: dict[str, list[ShadowPostOnlyOrder]] = {}
        self.filled: dict[str, list[ShadowPostOnlyOrder]] = {}
        self.created = 0
        self.filled_count = 0
        self.expired_count = 0
        self.cancelled_count = 0
        self.partial_count = 0
        self.partial_cancelled_count = 0
        self.last_probe_at: dict[tuple[str, str], float] = {}
        self._seen_trade_ids: set[tuple[str, str]] = set()
        self._trade_id_order: deque[tuple[float, tuple[str, str]]] = deque()

    def submit(self, book: OrderBook, signal: Signal, qty: Decimal, now: float | None = None) -> int | None:
        current = monotonic() if now is None else now
        if not book.valid or qty <= 0:
            return None
        key = (signal.symbol, signal.side)
        if current - self.last_probe_at.get(key, float("-inf")) < self.settings.maker_probe_cooldown_s:
            return None
        # Avoid stacking multiple counterfactual orders in the same queue while
        # one probe is still pending. Filled probes continue only for markouts.
        if self.pending.get(signal.symbol):
            return None
        if signal.side == "long":
            quote = book.best_bid
            visible = book.bids.get(quote, D("0")) if quote is not None else D("0")
        else:
            quote = book.best_ask
            visible = book.asks.get(quote, D("0")) if quote is not None else D("0")
        if quote is None or visible <= 0:
            return None
        queue_ahead = visible * D(str(self.settings.maker_queue_ahead_multiplier))
        expires = current + self.settings.maker_order_ttl_s
        created_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        db_id = self.store.create_post_only_probe(
            created_at=created_at, symbol=signal.symbol, side=signal.side,
            quote_price=quote, qty=qty, queue_ahead=queue_ahead,
            maker_fee_rate=self.settings.maker_fee_rate,
            ttl_s=self.settings.maker_order_ttl_s,
        )
        order = ShadowPostOnlyOrder(
            db_id=db_id, symbol=signal.symbol, side=signal.side,
            quote_price=quote, qty=qty, queue_initial=queue_ahead,
            queue_remaining=queue_ahead, created_monotonic=current,
            expires_monotonic=expires,
        )
        self.pending.setdefault(signal.symbol, []).append(order)
        self.last_probe_at[key] = current
        self.created += 1
        return db_id

    def on_trade(self, trade: TradePrint, now: float | None = None) -> None:
        current = monotonic() if now is None else now
        if trade.trade_id:
            # PublicTrade messages can be repeated across reconnect boundaries.
            # Never let one print consume simulated queue volume twice.
            cutoff = current - 120.0
            while self._trade_id_order and self._trade_id_order[0][0] < cutoff:
                _seen_at, old_key = self._trade_id_order.popleft()
                self._seen_trade_ids.discard(old_key)
            trade_key = (trade.symbol, trade.trade_id)
            if trade_key in self._seen_trade_ids:
                return
            self._seen_trade_ids.add(trade_key)
            self._trade_id_order.append((current, trade_key))
        orders = self.pending.get(trade.symbol, [])
        remaining_orders: list[ShadowPostOnlyOrder] = []
        for order in orders:
            if current >= order.expires_monotonic:
                self._expire(order)
                if order.filled_qty > 0:
                    # Preserve partial fills for post-expiry markout analysis even
                    # when the expiry is first noticed on a trade event.
                    self.filled.setdefault(order.symbol, []).append(order)
                continue
            eligible = (
                (order.side == "long" and trade.side == "Sell" and trade.price <= order.quote_price)
                or (order.side == "short" and trade.side == "Buy" and trade.price >= order.quote_price)
            )
            if eligible and order.filled_qty < order.qty:
                volume = trade.qty
                consumed_ahead = min(order.queue_remaining, volume)
                order.queue_remaining -= consumed_ahead
                volume -= consumed_ahead
                if volume > 0:
                    fill = min(order.qty - order.filled_qty, volume)
                    if fill > 0:
                        old_qty = order.filled_qty
                        new_qty = old_qty + fill
                        if order.filled_monotonic is None:
                            order.filled_monotonic = current
                        else:
                            # Markout horizon starts at quantity-weighted average
                            # fill time rather than the first tiny partial fill.
                            order.filled_monotonic = (
                                order.filled_monotonic * float(old_qty) + current * float(fill)
                            ) / float(new_qty)
                        order.filled_qty = new_qty
                        order.status = "filled" if order.filled_qty >= order.qty else "partial"
                        self._persist(order)
            if order.filled_qty >= order.qty:
                self.filled.setdefault(order.symbol, []).append(order)
                self.filled_count += 1
            else:
                remaining_orders.append(order)
        if remaining_orders:
            self.pending[trade.symbol] = remaining_orders
        else:
            self.pending.pop(trade.symbol, None)

    def on_book(self, book: OrderBook, now: float | None = None) -> None:
        current = monotonic() if now is None else now
        if not book.valid or book.mid is None:
            return
        orders = self.pending.get(book.symbol, [])
        remain: list[ShadowPostOnlyOrder] = []
        for order in orders:
            if current >= order.expires_monotonic:
                self._expire(order)
                if order.filled_qty > 0:
                    self.filled.setdefault(order.symbol, []).append(order)
            elif ((order.side == "long" and book.best_ask is not None and book.best_ask <= order.quote_price)
                  or (order.side == "short" and book.best_bid is not None and book.best_bid >= order.quote_price)):
                order.status = "post_only_would_cancel"
                self._persist(order)
                self.cancelled_count += 1
                if order.filled_qty > 0:
                    self.partial_cancelled_count += 1
                    self.filled.setdefault(order.symbol, []).append(order)
            else:
                remain.append(order)
        if remain:
            self.pending[book.symbol] = remain
        else:
            self.pending.pop(book.symbol, None)

        active = self.filled.get(book.symbol, [])
        keep: list[ShadowPostOnlyOrder] = []
        for order in active:
            age = current - (order.filled_monotonic if order.filled_monotonic is not None else current)
            for horizon in MARKOUT_HORIZONS:
                if horizon in order.markouts or age < horizon:
                    continue
                exit_side = "bid" if order.side == "long" else "ask"
                exit_price = self._exit_vwap(book, exit_side, order.filled_qty)
                if exit_price is None or order.quote_price <= 0:
                    continue
                sign = D("1") if order.side == "long" else D("-1")
                gross_bps = float((exit_price / order.quote_price - D("1")) * sign * D("10000"))
                # Maker fee on entry, taker fee and one exit slippage leg.
                fee_bps = (self.settings.maker_fee_rate + self.settings.fee_rate) * 10_000
                net_markout = gross_bps - fee_bps - self.settings.slippage_bps
                order.markouts[horizon] = net_markout
                self.store.update_post_only_probe(order.db_id, markout_horizon_s=horizon,
                                                  markout_net_bps=net_markout)
            if len(order.markouts) < len(MARKOUT_HORIZONS):
                keep.append(order)
            else:
                self._persist(order)
        if keep:
            self.filled[book.symbol] = keep
        else:
            self.filled.pop(book.symbol, None)

    def _exit_vwap(self, book: OrderBook, side: str, qty: Decimal) -> Decimal | None:
        """Conservative liquidation VWAP for the filled counterfactual quantity."""
        if qty <= 0:
            return None
        remaining = qty
        notional = D("0")
        for price, available in book.top_levels(side, depth=10_000):
            take = min(remaining, available)
            notional += price * take
            remaining -= take
            if remaining <= 0:
                break
        if remaining > 0:
            return None
        vwap = notional / qty
        slip = D(str(self.settings.slippage_bps)) / D("10000")
        return vwap * (D("1") - slip if side == "bid" else D("1") + slip)

    def _expire(self, order: ShadowPostOnlyOrder) -> None:
        if order.filled_qty > 0:
            order.status = "partial_expired"
            self.partial_count += 1
        else:
            order.status = "unfilled"
            self.expired_count += 1
        self._persist(order)

    def _persist(self, order: ShadowPostOnlyOrder) -> None:
        self.store.update_post_only_probe(
            order.db_id, status=order.status,
            filled_qty=order.filled_qty,
            queue_ahead_remaining=order.queue_remaining,
            filled_at=(datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                       if order.filled_monotonic is not None else None),
        )

    def summary(self) -> str:
        fill_rate = (self.filled_count / self.created * 100.0) if self.created else 0.0
        return (f"POST_ONLY_SHADOW created={self.created} full_fills={self.filled_count} "
                f"unfilled_expired={self.expired_count} post_only_cancelled={self.cancelled_count} "
                f"partial_expired={self.partial_count} partial_cancelled={self.partial_cancelled_count} "
                f"full_fill_rate={fill_rate:.1f}% pending={sum(map(len, self.pending.values()))}")
