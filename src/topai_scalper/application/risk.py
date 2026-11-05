from __future__ import annotations
from decimal import Decimal, ROUND_DOWN
from time import monotonic

from topai_scalper.config import Settings
from topai_scalper.domain.instruments import InstrumentRules
from topai_scalper.domain.market import OrderBook
from topai_scalper.domain.trading import Signal

D = Decimal
QTY_STEP = D("0.000001")


class RiskManager:
    """Centralized pre-trade and portfolio risk checks."""

    def __init__(self, settings: Settings, instrument_rules: dict[str, InstrumentRules] | None = None):
        self.settings = settings
        self.instrument_rules = instrument_rules or {}
        self.last_entry: dict[str, float] = {}
        self.loss_reentry_until: dict[tuple[str, str], float] = {}
        self.post_loss_symbol_until: dict[str, float] = {}
        self.consecutive_losses = 0
        self.breaker_until = 0.0
        self.reduced_risk_entries = 0
        self.daily_halt = False

    def register_open(self, symbol: str, now: float | None = None) -> None:
        self.last_entry[symbol] = monotonic() if now is None else now
        # Consume one post-breaker reduced-risk allowance per actual fill,
        # not per sizing calculation (service may re-size more than once).
        if self.reduced_risk_entries > 0:
            self.reduced_risk_entries -= 1

    def register_close(
        self, net_pnl: Decimal, now: float | None = None,
        symbol: str | None = None, side: str | None = None, reason: str | None = None,
    ) -> None:
        current = monotonic() if now is None else now
        if net_pnl < 0:
            self.consecutive_losses += 1
            if symbol:
                self.post_loss_symbol_until[symbol] = current + self.settings.post_loss_symbol_cooldown_s
            if symbol and side:
                cooldown = (
                    self.settings.no_progress_reentry_cooldown_s
                    if reason in {"NO_PROGRESS", "EARLY_INVALIDATION"}
                    else self.settings.loss_reentry_cooldown_s
                )
                self.loss_reentry_until[(symbol, side)] = current + cooldown
        elif net_pnl > 0:
            self.consecutive_losses = 0
        if self.consecutive_losses >= self.settings.max_consecutive_losses:
            current = monotonic() if now is None else now
            self.breaker_until = current + self.settings.circuit_breaker_s
            self.reduced_risk_entries = 3
            self.consecutive_losses = 0

    def validate(
        self, signal: Signal, book: OrderBook, now: float, daily_net_pnl: Decimal,
        balance: Decimal, positions: dict, initial_balance: Decimal,
    ) -> tuple[bool, str]:
        if self.daily_halt:
            return False, "daily_loss_halt"
        if daily_net_pnl <= -initial_balance * D(str(self.settings.daily_loss_limit_pct)):
            self.daily_halt = True
            return False, "daily_loss_limit"
        if not book.is_fresh(self.settings.max_book_age_s, now):
            return False, "stale_orderbook"
        if book.spread_bps is None or book.spread_bps > self.settings.max_spread_bps:
            return False, "spread_too_wide"
        if signal.symbol in positions:
            return False, "position_already_open"
        if len(positions) >= self.settings.max_positions:
            return False, "max_positions"
        same_direction = sum(1 for p in positions.values() if p.side == signal.side)
        if same_direction >= self.settings.max_same_direction_positions:
            return False, "same_direction_exposure_limit"
        if now < self.breaker_until:
            return False, "circuit_breaker"
        same_side_until = self.loss_reentry_until.get((signal.symbol, signal.side), 0.0)
        if now < same_side_until:
            return False, "loss_reentry_cooldown"
        if now < self.post_loss_symbol_until.get(signal.symbol, 0.0):
            return False, "post_loss_symbol_cooldown"
        last = self.last_entry.get(signal.symbol)
        if last is not None and now - last < self.settings.cooldown_s:
            return False, "symbol_cooldown"
        return True, "accepted"

    def size_order(
        self, signal: Signal, book: OrderBook, balance: Decimal,
        initial_balance: Decimal, positions: dict,
    ) -> Decimal:
        if book.mid is None or signal.stop_bps <= 0:
            return D("0")
        risk_fraction = D(str(self.settings.risk_per_trade_pct))
        risk_fraction *= D(str(max(0.1, min(1.0, signal.risk_multiplier))))
        if self.reduced_risk_entries > 0:
            risk_fraction *= D("0.5")
        risk_budget = max(D("0"), balance) * risk_fraction
        # Include expected round-trip costs in the loss budget: stop movement alone
        # understates the cash loss when the position is actually liquidated.
        risk_distance_bps = D(str(signal.stop_bps + signal.round_trip_cost_bps))
        stop_fraction = risk_distance_bps / D("10000")
        qty_by_risk = risk_budget / (book.mid * stop_fraction)
        per_position_cap = initial_balance * D(str(self.settings.max_position_exposure_pct))
        qty_by_position_cap = per_position_cap / book.mid
        total_open_notional = sum((p.qty * p.entry_price for p in positions.values()), D("0"))
        total_cap = initial_balance * D(str(self.settings.max_total_exposure_pct))
        remaining_cap = max(D("0"), total_cap - total_open_notional)
        qty_by_total_cap = remaining_cap / book.mid if book.mid > 0 else D("0")
        qty = min(qty_by_risk, qty_by_position_cap, qty_by_total_cap)
        rules = self.instrument_rules.get(signal.symbol)
        qty_step = rules.qty_step if rules is not None else QTY_STEP
        min_qty = rules.min_order_qty if rules is not None else D("0")
        min_notional = max(D(str(self.settings.min_notional)),
                           rules.min_notional if rules is not None else D("0"))
        max_market_qty = rules.max_market_order_qty if rules is not None else D("0")
        if max_market_qty > 0:
            qty = min(qty, max_market_qty)
        if qty_step <= 0:
            return D("0")
        qty = (qty / qty_step).to_integral_value(rounding=ROUND_DOWN) * qty_step
        if qty < min_qty or qty * book.mid < min_notional:
            return D("0")
        return qty
