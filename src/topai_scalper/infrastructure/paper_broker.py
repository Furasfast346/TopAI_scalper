from __future__ import annotations
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from time import monotonic

from topai_scalper.domain.instruments import InstrumentRules
from topai_scalper.domain.market import OrderBook
from topai_scalper.domain.trading import ClosedTrade, Position, Signal

D = Decimal
QTY_STEP = D("0.000001")


class PaperBroker:
    """PAPER-only taker simulator. No exchange order endpoint exists in this class."""

    def __init__(self, initial_balance: Decimal, fee_rate: Decimal, slippage_bps: Decimal,
                 instrument_rules: dict[str, InstrumentRules] | None = None):
        if initial_balance <= 0 or fee_rate < 0 or slippage_bps < 0:
            raise ValueError("invalid paper broker parameters")
        self.initial_balance = initial_balance
        self.balance = initial_balance
        self.fee_rate = fee_rate
        self.slippage_bps = slippage_bps
        self.instrument_rules = instrument_rules or {}
        self.positions: dict[str, Position] = {}
        self.closed_trades: list[ClosedTrade] = []
        self.daily_realized_pnl = D("0")

    def _fill_price(self, book: OrderBook, order_side: str, qty: Decimal) -> Decimal | None:
        # Walk visible L2 levels instead of pretending the entire order fills at top-of-book.
        levels = book.top_levels("ask" if order_side == "Buy" else "bid", depth=10_000)
        if not levels or qty <= 0:
            return None
        remaining = qty
        notional = D("0")
        for price, available in levels:
            filled = min(remaining, available)
            notional += filled * price
            remaining -= filled
            if remaining <= 0:
                break
        # Conservative all-or-none simulation: reject if visible depth cannot fill the size.
        if remaining > 0:
            return None
        vwap = notional / qty
        slip = self.slippage_bps / D("10000")
        return vwap * (D("1") + slip if order_side == "Buy" else D("1") - slip)

    def estimate_round_trip_cost_bps(self, book: OrderBook, side: str, qty: Decimal) -> float | None:
        """Estimate fees + slippage + spread + visible-depth impact for this exact size."""
        entry_side, exit_side = (("Buy", "Sell") if side == "long" else ("Sell", "Buy"))
        entry = self._fill_price(book, entry_side, qty)
        exit_ = self._fill_price(book, exit_side, qty)
        if entry is None or exit_ is None or book.mid is None or book.mid <= 0:
            return None
        price_cost_bps = abs(entry - exit_) / book.mid * D("10000")
        fee_cost_bps = D("2") * self.fee_rate * D("10000")
        return float(price_cost_bps + fee_cost_bps)

    def estimate_passive_round_trip_cost_bps(
        self, book: OrderBook, side: str, qty: Decimal, maker_fee_rate: Decimal,
    ) -> float | None:
        """Estimate maker entry + taker liquidation cost for an exact paper size."""
        if book.mid is None or qty <= 0 or maker_fee_rate < 0:
            return None
        quote = book.best_bid if side == "long" else book.best_ask
        exit_order_side = "Sell" if side == "long" else "Buy"
        if quote is None:
            return None
        exit_price = self._fill_price(book, exit_order_side, qty)
        if exit_price is None:
            return None
        price_cost = abs(exit_price - quote) / book.mid * D("10000")
        fee_cost = (maker_fee_rate + self.fee_rate) * D("10000")
        return float(price_cost + fee_cost)

    def open_passive_fill(
        self, signal: Signal, fill_price: Decimal, qty: Decimal, now: float,
        maker_fee_rate: Decimal,
    ) -> Position | None:
        """Book one simulated passive fill, merging subsequent partial fills."""
        if fill_price <= 0 or qty <= 0 or maker_fee_rate < 0:
            return None
        current = self.positions.get(signal.symbol)
        if current is not None and current.side != signal.side:
            return None
        fee = fill_price * qty * maker_fee_rate
        if fee >= self.balance:
            return None
        self.balance -= fee
        utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        if current is None:
            position = Position(
                symbol=signal.symbol, side=signal.side, qty=qty, entry_price=fill_price,
                entry_fee=fee, opened_monotonic=now, opened_utc=utc,
                mode=signal.mode, regime=signal.regime, signal_score=signal.score,
                target_bps=signal.target_bps, stop_bps=signal.stop_bps,
                round_trip_cost_bps=signal.round_trip_cost_bps,
                best_favorable_price=fill_price, worst_adverse_price=fill_price,
                last_favorable_monotonic=now, holding_horizon_s=signal.holding_horizon_s,
                entry_timing=signal.entry_timing, pullback_depth_bps=signal.pullback_depth_bps,
            )
            self.positions[signal.symbol] = position
            return position

        old_qty = current.qty
        new_qty = old_qty + qty
        current.entry_price = (current.entry_price * old_qty + fill_price * qty) / new_qty
        current.qty = new_qty
        current.entry_fee += fee
        current.round_trip_cost_bps = max(current.round_trip_cost_bps, signal.round_trip_cost_bps)
        current.target_bps = min(current.target_bps, signal.target_bps)
        current.stop_bps = min(current.stop_bps, signal.stop_bps)
        return current

    def open_position(self, signal: Signal, book: OrderBook, qty: Decimal, now: float) -> Position | None:
        if signal.symbol in self.positions or not book.valid or qty <= 0:
            return None
        rules = self.instrument_rules.get(signal.symbol)
        qty_step = rules.qty_step if rules is not None else QTY_STEP
        if qty_step <= 0:
            return None
        qty = (qty / qty_step).to_integral_value(rounding=ROUND_DOWN) * qty_step
        if qty <= 0:
            return None
        if rules is not None:
            if qty < rules.min_order_qty:
                return None
            if book.mid is not None and qty * book.mid < rules.min_notional:
                return None
            if rules.max_market_order_qty > 0 and qty > rules.max_market_order_qty:
                return None
        order_side = "Buy" if signal.side == "long" else "Sell"
        price = self._fill_price(book, order_side, qty)
        if price is None:
            return None
        fee = price * qty * self.fee_rate
        if fee >= self.balance:
            return None
        self.balance -= fee
        utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        position = Position(
            symbol=signal.symbol, side=signal.side, qty=qty, entry_price=price,
            entry_fee=fee, opened_monotonic=now, opened_utc=utc,
            mode=signal.mode, regime=signal.regime, signal_score=signal.score,
            target_bps=signal.target_bps, stop_bps=signal.stop_bps,
            round_trip_cost_bps=signal.round_trip_cost_bps,
            best_favorable_price=price, worst_adverse_price=price,
            last_favorable_monotonic=now, holding_horizon_s=signal.holding_horizon_s,
            entry_timing=signal.entry_timing, pullback_depth_bps=signal.pullback_depth_bps,
        )
        self.positions[signal.symbol] = position
        return position

    def close_position(self, book: OrderBook, now: float, reason: str) -> ClosedTrade | None:
        position = self.positions.get(book.symbol)
        if position is None or not book.valid:
            return None
        order_side = "Sell" if position.side == "long" else "Buy"
        exit_price = self._fill_price(book, order_side, position.qty)
        if exit_price is None:
            return None
        gross = (exit_price - position.entry_price) * position.qty
        if position.side == "short":
            gross = -gross
        exit_fee = exit_price * position.qty * self.fee_rate
        fees = position.entry_fee + exit_fee
        net = gross - fees
        # Entry fee was deducted on entry; only exit fee and gross are settled now.
        self.balance += gross - exit_fee
        self.daily_realized_pnl += net
        duration = max(0.0, now - position.opened_monotonic)
        closed = ClosedTrade(
            symbol=position.symbol, side=position.side, qty=position.qty,
            entry_price=position.entry_price, exit_price=exit_price,
            gross_pnl=gross, fees=fees, net_pnl=net,
            opened_utc=position.opened_utc,
            closed_utc=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            duration_s=duration, reason=reason, mode=position.mode, regime=position.regime,
            signal_score=position.signal_score, target_bps=position.target_bps,
            stop_bps=position.stop_bps, round_trip_cost_bps=position.round_trip_cost_bps,
            mfe_bps=position.mfe_bps, mae_bps=position.mae_bps,
            mfe_60s_bps=position.mfe_60s_bps, mfe_120s_bps=position.mfe_120s_bps,
            mfe_180s_bps=position.mfe_180s_bps, entry_features=position.entry_features,
            holding_horizon_s=position.holding_horizon_s, mfe_300s_bps=position.mfe_300s_bps,
            entry_timing=position.entry_timing, pullback_depth_bps=position.pullback_depth_bps,
        )
        self.closed_trades.append(closed)
        del self.positions[book.symbol]
        return closed

    def mark_to_market_equity(self, books: dict[str, OrderBook]) -> Decimal:
        equity = self.balance
        for symbol, position in self.positions.items():
            book = books.get(symbol)
            if not book or not book.valid:
                continue
            # Liquidation-side mark: bid for long, ask for short, plus slippage and exit fee.
            order_side = "Sell" if position.side == "long" else "Buy"
            exit_price = self._fill_price(book, order_side, position.qty)
            if exit_price is None:
                continue
            gross = (exit_price - position.entry_price) * position.qty
            if position.side == "short":
                gross = -gross
            estimated_exit_fee = exit_price * position.qty * self.fee_rate
            equity += gross - estimated_exit_fee
        return equity
