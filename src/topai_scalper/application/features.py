from __future__ import annotations

from collections import deque
from decimal import Decimal
from math import isfinite, sqrt, tanh
from time import time

from topai_scalper.domain.market import OrderBook, TradePrint
from topai_scalper.domain.trading import MarketFeatures

D = Decimal


class FeatureEngine:
    """Causal event-driven features from public trades and Bybit L2 updates.

    The OFI implementation follows the best-bid/best-ask event definition used by
    Cont, Kukanov & Stoikov. It is normalized by displayed BBO depth and clipped
    through tanh; it is a pressure feature, not a calibrated price forecast.
    """

    def __init__(self, symbols: tuple[str, ...], history_s: int = 120,
                 anchor_tolerance_ms: int = 1_500, continuity_gap_ms: int = 5_000):
        self.history_ms = history_s * 1000
        self.anchor_tolerance_ms = anchor_tolerance_ms
        self.continuity_gap_ms = continuity_gap_ms
        self.trades: dict[str, deque[TradePrint]] = {s: deque() for s in symbols}
        self.trade_ids: dict[str, set[str]] = {s: set() for s in symbols}
        self.mids: dict[str, deque[tuple[int, Decimal]]] = {s: deque() for s in symbols}
        self.ofi_events: dict[str, deque[tuple[int, float]]] = {s: deque() for s in symbols}
        self.last_bbo: dict[str, tuple[Decimal, Decimal, Decimal, Decimal]] = {}
        self.last_micro_edge: dict[str, float] = {}
        self.last_depth_imbalance: dict[str, float] = {}
        self.last_features: dict[str, MarketFeatures] = {}

    @staticmethod
    def _trade_clock_ms(trade: TradePrint) -> int:
        return trade.received_monotonic_ms or trade.timestamp_ms

    def on_trade(self, trade: TradePrint) -> None:
        queue = self.trades.get(trade.symbol)
        if queue is None:
            return
        event_clock = self._trade_clock_ms(trade)
        if queue and event_clock < self._trade_clock_ms(queue[-1]):
            return
        if trade.trade_id:
            seen = self.trade_ids[trade.symbol]
            if trade.trade_id in seen:
                return
            seen.add(trade.trade_id)
        queue.append(trade)
        cutoff = event_clock - self.history_ms
        while queue and self._trade_clock_ms(queue[0]) < cutoff:
            removed = queue.popleft()
            if removed.trade_id:
                self.trade_ids[trade.symbol].discard(removed.trade_id)

    @staticmethod
    def _flow_stats(queue: deque[TradePrint], now_ms: int, window_ms: int,
                    *, receive_clock: bool = False) -> tuple[float, int, float]:
        signed = total = 0.0
        count = 0
        cutoff = now_ms - window_ms
        for trade in reversed(queue):
            event_clock = trade.received_monotonic_ms if receive_clock else trade.timestamp_ms
            if receive_clock and trade.received_monotonic_ms <= 0:
                continue
            if event_clock > now_ms:
                continue
            if event_clock < cutoff:
                break
            notional = float(trade.notional)
            total += notional
            signed += notional if trade.side == "Buy" else -notional
            count += 1
        return (signed / total if total > 0 else 0.0), count, total

    @staticmethod
    def _flow(queue: deque[TradePrint], now_ms: int, window_ms: int) -> tuple[float, int]:
        flow, count, _ = FeatureEngine._flow_stats(queue, now_ms, window_ms)
        return flow, count

    @staticmethod
    def _point_at_or_before(points: deque[tuple[int, Decimal]], target_ms: int) -> Decimal | None:
        for ts, price in reversed(points):
            if ts <= target_ms:
                return price
        return None

    @staticmethod
    def _has_anchor(points: deque[tuple[int, Decimal]], target_ms: int, tolerance_ms: int) -> bool:
        for ts, _ in reversed(points):
            if ts <= target_ms:
                return target_ms - ts <= tolerance_ms
        return False

    @staticmethod
    def _return_bps(current: Decimal, anchor: Decimal | None) -> float:
        if anchor is None or anchor <= 0:
            return 0.0
        return float((current / anchor - D("1")) * D("10000"))

    @staticmethod
    def _book_depth(book: OrderBook, side: str, depth: int) -> float:
        levels = book.top_levels(side, depth)
        return sum(float(price * qty) / sqrt(rank) for rank, (price, qty) in enumerate(levels, start=1))

    @staticmethod
    def _bbo_ofi_delta(book: OrderBook, previous: tuple[Decimal, Decimal, Decimal, Decimal] | None) -> float:
        """Best-quote OFI in quote currency; positive values indicate buy pressure."""
        bid, ask = book.best_bid, book.best_ask
        if bid is None or ask is None:
            return 0.0
        bid_qty = book.bids.get(bid, D("0"))
        ask_qty = book.asks.get(ask, D("0"))
        if bid_qty <= 0 or ask_qty <= 0:
            return 0.0
        if previous is None:
            return 0.0
        prev_bid, prev_bid_qty, prev_ask, prev_ask_qty = previous

        if bid > prev_bid:
            bid_delta = bid * bid_qty
        elif bid < prev_bid:
            bid_delta = -prev_bid * prev_bid_qty
        else:
            bid_delta = bid * (bid_qty - prev_bid_qty)

        if ask < prev_ask:
            ask_delta = -ask * ask_qty
        elif ask > prev_ask:
            ask_delta = prev_ask * prev_ask_qty
        else:
            ask_delta = -ask * (ask_qty - prev_ask_qty)
        return float(bid_delta + ask_delta)

    @staticmethod
    def _normalized_ofi(events: deque[tuple[int, float]], now_ms: int,
                        window_ms: int, bbo_depth_usd: float) -> tuple[float, int]:
        cutoff = now_ms - window_ms
        values = [value for ts, value in events if cutoff <= ts <= now_ms]
        if not values or bbo_depth_usd <= 0:
            return 0.0, len(values)
        pressure = sum(values) / max(1.0, bbo_depth_usd * 1.5)
        return max(-1.0, min(1.0, tanh(pressure))), len(values)

    def on_book(self, book: OrderBook) -> MarketFeatures | None:
        if not book.valid or book.mid is None or book.best_bid is None or book.best_ask is None:
            return None
        symbol = book.symbol
        exchange_now_ms = book.exchange_ts_ms or int(time() * 1000)
        market_now_ms = int(book.received_at * 1000) if book.received_at > 0 else exchange_now_ms
        points = self.mids.get(symbol)
        if points is None:
            return None
        if points and market_now_ms < points[-1][0]:
            return None
        if points and market_now_ms - points[-1][0] > self.continuity_gap_ms:
            points.clear()
            self.ofi_events[symbol].clear()
            self.last_bbo.pop(symbol, None)
            self.last_micro_edge.pop(symbol, None)
            self.last_depth_imbalance.pop(symbol, None)

        if not points or market_now_ms != points[-1][0] or book.mid != points[-1][1]:
            points.append((market_now_ms, book.mid))
        cutoff = market_now_ms - self.history_ms - self.anchor_tolerance_ms
        while points and points[0][0] < cutoff:
            points.popleft()

        bbo = (
            book.best_bid, book.bids.get(book.best_bid, D("0")),
            book.best_ask, book.asks.get(book.best_ask, D("0")),
        )
        ofi_delta = self._bbo_ofi_delta(book, self.last_bbo.get(symbol))
        if self.last_bbo.get(symbol) is not None:
            self.ofi_events[symbol].append((market_now_ms, ofi_delta))
        self.last_bbo[symbol] = bbo
        ofi_cutoff = market_now_ms - 15_000
        while self.ofi_events[symbol] and self.ofi_events[symbol][0][0] < ofi_cutoff:
            self.ofi_events[symbol].popleft()

        trade_queue = self.trades[symbol]
        receive_clock = bool(trade_queue and trade_queue[-1].received_monotonic_ms > 0)
        flow_now_ms = market_now_ms if receive_clock else exchange_now_ms
        flow1, n1, notional1 = self._flow_stats(trade_queue, flow_now_ms, 1_000, receive_clock=receive_clock)
        flow3, n3, notional3 = self._flow_stats(trade_queue, flow_now_ms, 3_000, receive_clock=receive_clock)
        flow5, n5, notional5 = self._flow_stats(trade_queue, flow_now_ms, 5_000, receive_clock=receive_clock)
        flow15, n15, notional15 = self._flow_stats(trade_queue, flow_now_ms, 15_000, receive_clock=receive_clock)

        mid = book.mid
        ret5 = self._return_bps(mid, self._point_at_or_before(points, market_now_ms - 5_000))
        ret15 = self._return_bps(mid, self._point_at_or_before(points, market_now_ms - 15_000))
        ret30 = self._return_bps(mid, self._point_at_or_before(points, market_now_ms - 30_000))
        last30 = [(ts, p) for ts, p in points if ts >= market_now_ms - 30_000]
        last5 = [(ts, p) for ts, p in points if ts >= market_now_ms - 5_000]
        range30 = self._range_bps([p for _, p in last30], mid)
        range5 = self._range_bps([p for _, p in last5], mid)

        def range_position(window_ms: int) -> float:
            prices = [price for ts, price in points if ts >= market_now_ms - window_ms]
            if len(prices) < 2:
                return 0.5
            low, high = min(prices), max(prices)
            if high <= low:
                return 0.5
            return max(0.0, min(1.0, float((mid - low) / (high - low))))

        history_ready = (
            len(points) >= 20
            and all(self._has_anchor(points, market_now_ms - window, self.anchor_tolerance_ms)
                    for window in (5_000, 15_000, 30_000, 60_000, 120_000))
        )
        returns: list[float] = []
        previous: Decimal | None = None
        previous_ts = 0
        for ts, price in last30:
            if previous is None or ts - previous_ts >= 100:
                if previous is not None and previous > 0:
                    returns.append(float((price / previous - D("1")) * D("10000")))
                previous, previous_ts = price, ts
        realized_vol = sqrt(sum(value * value for value in returns)) if returns else 0.0

        last20 = [p for ts, p in points if ts >= market_now_ms - 20_000]
        path = sum(abs(float(last20[i] - last20[i - 1])) for i in range(1, len(last20)))
        net = abs(float(last20[-1] - last20[0])) if len(last20) >= 2 else 0.0
        efficiency = min(1.0, net / path) if path > 0 else 0.0

        mean_z = 0.0
        if len(last30) >= 10:
            values = [float(p) for _, p in last30]
            mean = sum(values) / len(values)
            variance = sum((x - mean) ** 2 for x in values) / max(1, len(values) - 1)
            stdev = sqrt(variance)
            if stdev > 0:
                mean_z = (float(mid) - mean) / stdev

        bid5 = self._book_depth(book, "bid", 5)
        ask5 = self._book_depth(book, "ask", 5)
        bid10 = self._book_depth(book, "bid", 10)
        ask10 = self._book_depth(book, "ask", 10)
        obi5 = (bid5 - ask5) / (bid5 + ask5) if bid5 + ask5 else 0.0
        obi10 = (bid10 - ask10) / (bid10 + ask10) if bid10 + ask10 else 0.0
        bbo_depth = float(book.best_bid * bbo[1] + book.best_ask * bbo[3])
        ofi1, _ = self._normalized_ofi(self.ofi_events[symbol], market_now_ms, 1_000, bbo_depth)
        ofi5, ofi_count5 = self._normalized_ofi(self.ofi_events[symbol], market_now_ms, 5_000, bbo_depth)
        ofi15, _ = self._normalized_ofi(self.ofi_events[symbol], market_now_ms, 15_000, bbo_depth)

        best_bid, best_ask = book.best_bid, book.best_ask
        bid_qty, ask_qty = bbo[1], bbo[3]
        micro_edge = 0.0
        if bid_qty + ask_qty > 0:
            micro = (best_ask * bid_qty + best_bid * ask_qty) / (bid_qty + ask_qty)
            micro_edge = self._return_bps(micro, mid)
        micro_change = micro_edge - self.last_micro_edge.get(symbol, micro_edge)
        depth_change = obi5 - self.last_depth_imbalance.get(symbol, obi5)
        self.last_micro_edge[symbol] = micro_edge
        self.last_depth_imbalance[symbol] = obi5

        intensity_ratio = (notional5 / 5.0) / max(1.0, notional15 / 15.0) if notional15 > 0 else 1.0
        intensity_ratio = max(0.0, min(5.0, intensity_ratio))
        result = MarketFeatures(
            symbol=symbol, timestamp_ms=exchange_now_ms, mid=mid,
            spread_bps=book.spread_bps or 0.0,
            flow_5s=flow5, flow_15s=flow15, flow_prints_5s=n5,
            flow_prints_15s=n15, trade_notional_5s=notional5,
            trade_notional_15s=notional15,
            return_5s_bps=ret5, return_15s_bps=ret15, return_30s_bps=ret30,
            range_5s_bps=range5, range_30s_bps=range30,
            realized_vol_30s_bps=realized_vol, efficiency_20s=efficiency,
            mean_zscore_30s=mean_z, book_imbalance_5=obi5, book_imbalance_10=obi10,
            microprice_edge_bps=micro_edge, bid_depth_usd_5=bid5, ask_depth_usd_5=ask5,
            range_position_30s=range_position(30_000),
            range_position_60s=range_position(60_000),
            range_position_120s=range_position(120_000),
            history_ready=history_ready, received_monotonic_ms=market_now_ms,
            flow_1s=flow1, flow_3s=flow3, flow_prints_1s=n1,
            trade_notional_1s=notional1, ofi_1s=ofi1, ofi_5s=ofi5,
            ofi_15s=ofi15, ofi_updates_5s=ofi_count5,
            microprice_edge_change_bps=micro_change,
            depth_imbalance_change=depth_change,
            trade_intensity_ratio=intensity_ratio,
        )
        self.last_features[symbol] = result
        return result

    @staticmethod
    def _range_bps(prices: list[Decimal], mid: Decimal) -> float:
        if len(prices) < 2 or mid <= 0:
            return 0.0
        return float((max(prices) - min(prices)) / mid * D("10000"))

    def latest(self, symbol: str) -> MarketFeatures | None:
        return self.last_features.get(symbol)
