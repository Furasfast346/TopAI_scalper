from __future__ import annotations
from decimal import Decimal
from time import monotonic

from topai_scalper.config import Settings
from topai_scalper.domain.market import OrderBook
from topai_scalper.domain.trading import MarketFeatures, Position

D = Decimal


class PositionManager:
    """Triple-barrier exits with a conservative progress check and trailing protection."""

    def __init__(self, settings: Settings):
        self.settings = settings

    @staticmethod
    def _liquidation_mark(book: OrderBook, side: str) -> Decimal | None:
        return book.best_bid if side == "long" else book.best_ask

    def evaluate(self, position: Position, book: OrderBook, features: MarketFeatures, now: float) -> str | None:
        mark = self._liquidation_mark(book, position.side)
        if mark is None or position.entry_price <= 0:
            return None
        sign = D("1") if position.side == "long" else D("-1")
        move_bps = float((mark / position.entry_price - D("1")) * D("10000") * sign)
        if move_bps > position.mfe_bps:
            position.mfe_bps = move_bps
            position.last_favorable_monotonic = now
            position.best_favorable_price = mark
        if -move_bps > position.mae_bps:
            position.mae_bps = -move_bps
            position.worst_adverse_price = mark

        age = max(0.0, now - position.opened_monotonic)
        if age >= 60 and position.mfe_60s_bps is None:
            position.mfe_60s_bps = position.mfe_bps
        if age >= 120 and position.mfe_120s_bps is None:
            position.mfe_120s_bps = position.mfe_bps
        if age >= 180 and position.mfe_180s_bps is None:
            position.mfe_180s_bps = position.mfe_bps
        if age >= 300 and position.mfe_300s_bps is None:
            position.mfe_300s_bps = position.mfe_bps

        cost = position.round_trip_cost_bps
        if move_bps <= -position.stop_bps:
            return "STOP_LOSS"
        if move_bps >= position.target_bps:
            return "TAKE_PROFIT"

        trailing_activation = cost * self.settings.trailing_activation_cost_multiple
        trailing_distance = max(2.0, cost * self.settings.trailing_distance_cost_multiple)
        # A trailing level must preserve a cushion above estimated round-trip costs.
        # If price gaps through that level, we still exit at the observable mark;
        # no software rule can guarantee the intended fill price through a gap.
        trailing_lock_floor = cost * self.settings.trailing_profit_lock_cost_multiple
        trailing_level = max(trailing_lock_floor, position.mfe_bps - trailing_distance)
        if position.mfe_bps >= trailing_activation and move_bps <= trailing_level:
            return "TRAILING_STOP"

        progress_age = max(0.0, now - position.last_favorable_monotonic)
        # Fast-failure guard: an entry that has made almost no favorable progress,
        # stopped making new highs/lows, and is already materially adverse is
        # exited before the ordinary no-progress timeout.
        if (
            age >= self.settings.fast_failure_after_s
            and progress_age >= self.settings.fast_failure_progress_quiet_s
            and position.mfe_bps < cost * self.settings.fast_failure_mfe_cost_multiple
            and move_bps <= -cost * self.settings.fast_failure_adverse_cost_multiple
        ):
            return "EARLY_INVALIDATION"

        if (
            features.history_ready
            and age >= self.settings.early_stale_after_s
            and progress_age >= self.settings.early_stale_progress_quiet_s
            and position.mfe_bps < cost * 0.65
        ):
            side_sign = 1 if position.side == "long" else -1
            flow = 0.62 * features.flow_5s + 0.38 * features.flow_15s
            aligned = (
                features.return_5s_bps * side_sign > 0
                and flow * side_sign > 0.08
                and (features.book_imbalance_5 * side_sign > -0.10 or features.microprice_edge_bps * side_sign > 0.2)
            )
            if not aligned or move_bps < 0:
                return "NO_PROGRESS"

        if age >= position.holding_horizon_s:
            return "TIME_STOP"
        return None
