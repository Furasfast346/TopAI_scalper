from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import replace
from math import isfinite, sqrt, tanh

from topai_scalper.config import Settings
from topai_scalper.domain.trading import Decision, MarketFeatures, Signal


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _sign(value: float) -> int:
    return 1 if value > 0 else -1 if value < 0 else 0


class RegimeDetector:
    """Causal state classifier. UNKNOWN is valid; SHOCK is a hard risk veto."""

    def __init__(self, settings: Settings):
        self.settings = settings

    def has_recent_market_activity(self, f: MarketFeatures) -> bool:
        return (
            f.flow_prints_5s >= 1
            or f.flow_prints_15s >= self.settings.min_flow_prints_15s
            or f.ofi_updates_5s >= 2
        )

    def has_recent_trade_activity(self, f: MarketFeatures) -> bool:
        return self.has_recent_market_activity(f)

    def detect(self, f: MarketFeatures) -> str:
        if (f.realized_vol_30s_bps >= self.settings.max_realized_vol_bps
                or f.range_5s_bps >= 30.0):
            return "SHOCK"

        aligned = f.return_5s_bps * f.return_15s_bps > 0
        if (aligned and f.efficiency_20s >= self.settings.trend_efficiency_min
                and abs(f.return_15s_bps) >= self.settings.trend_return_min_bps):
            return "TREND"

        if abs(f.mean_zscore_30s) >= 1.25 and f.efficiency_20s <= 0.38:
            return "RANGE"

        pressure = max(
            abs(f.flow_1s), abs(f.flow_5s), abs(f.ofi_1s), abs(f.ofi_5s),
            abs(f.book_imbalance_5), abs(f.microprice_edge_bps),
        )
        if pressure >= 0.12 or abs(f.return_5s_bps) >= 0.40:
            return "TRANSITION"
        return "UNKNOWN"


class StrategyEngine:
    """Microstructure strategy with explicit anti-chase and pullback/reclaim timing.

    Score is directional conviction, not a calibrated probability. The volatility
    budget is a conservative screening proxy, not a forecast. Taker entries still
    require that the budget clear estimated execution costs; no profitability claim
    is made until independent event-level replay and paper results support it.
    """

    # Weights emphasize complementary microstructure observations: event OFI,
    # microprice displacement and L2 depth. These are research priors, not
    # coefficients fitted to (or validated on) a large independent dataset.
    WEIGHTS = {
        "momentum": 0.05,
        "trade_flow": 0.16,
        "ofi": 0.30,
        "depth": 0.20,
        "microprice": 0.24,
        "absorption": 0.02,
        "microprice_change": 0.03,
    }

    def __init__(self, settings: Settings):
        self.settings = settings
        self.regimes = RegimeDetector(settings)
        self._price_history: dict[str, deque[tuple[int, float]]] = defaultdict(deque)

    def _record_price(self, f: MarketFeatures) -> int:
        # Use the local monotonic receive clock for live state. Bybit matching-
        # engine timestamps (cts) can stall or jump; they are not a safe clock
        # for measuring a 30-second pullback. Historical snapshots fall back to
        # exchange timestamp_ms because monotonic clocks are process-local.
        ts = int(f.received_monotonic_ms or f.timestamp_ms)
        price = float(f.mid)
        q = self._price_history[f.symbol]
        if q and ts < q[-1][0]:
            return ts
        if q and ts == q[-1][0]:
            q[-1] = (ts, price)
        else:
            q.append((ts, price))
        cutoff = ts - max(60_000, int(self.settings.rocket_state_ttl_s * 1000))
        while q and q[0][0] < cutoff:
            q.popleft()
        return ts

    def _pullback_reclaim(self, f: MarketFeatures, side_sign: int, now_ms: int) -> tuple[bool, float]:
        """Validate impulse -> meaningful pullback -> renewed pressure.

        This is intentionally stateful: a single snapshot at a range extreme is
        not sufficient evidence of a retest. The prior impulse and retracement
        must both exist in the per-symbol price path.
        """
        q = self._price_history.get(f.symbol)
        if not q or f.mid <= 0:
            return False, 0.0
        lookback_ms = int(self.settings.rocket_state_ttl_s * 1000)
        exclusion_ms = 3_000
        prior = [(ts, price) for ts, price in q
                 if now_ms - lookback_ms <= ts <= now_ms - exclusion_ms]
        if len(prior) < 4:
            return False, 0.0

        start_price = prior[0][1]
        current = float(f.mid)
        if start_price <= 0:
            return False, 0.0
        if side_sign > 0:
            extreme = max(price for _, price in prior)
            impulse_bps = (extreme / start_price - 1.0) * 10_000.0
            depth_bps = max(0.0, (extreme - current) / current * 10_000.0)
            reclaim = (
                f.return_5s_bps >= self.settings.rocket_reclaim_min_5s_bps
                and f.return_15s_bps >= self.settings.rocket_reclaim_min_15s_bps
            )
        else:
            extreme = min(price for _, price in prior)
            impulse_bps = (start_price / extreme - 1.0) * 10_000.0 if extreme > 0 else 0.0
            depth_bps = max(0.0, (current - extreme) / current * 10_000.0)
            reclaim = (
                f.return_5s_bps <= -self.settings.rocket_reclaim_min_5s_bps
                and f.return_15s_bps <= -self.settings.rocket_reclaim_min_15s_bps
            )

        if impulse_bps < self.settings.rocket_min_impulse_bps:
            return False, depth_bps
        min_depth = max(
            self.settings.rocket_pullback_min_bps,
            impulse_bps * self.settings.rocket_pullback_fraction,
        )
        max_depth = max(min_depth, impulse_bps * self.settings.rocket_pullback_max_fraction)
        flow_reclaimed = (
            side_sign * f.flow_5s >= 0.08
            or (side_sign * f.flow_15s >= 0.15 and side_sign * f.ofi_5s >= 0.10)
        )
        book_reclaimed = (
            side_sign * f.microprice_edge_bps > 0.01
            and (side_sign * f.ofi_5s > 0.08 or side_sign * f.book_imbalance_5 > 0.10)
        )
        return (min_depth <= depth_bps <= max_depth and reclaim
                and flow_reclaimed and book_reclaimed), depth_bps

    def round_trip_cost_bps(self, f: MarketFeatures) -> float:
        # Conservative top-level estimate. The broker replaces it with exact-size
        # L2 VWAP + both fees + slippage before any simulated taker fill.
        return max(0.0, f.spread_bps) + 2 * self.settings.fee_rate * 10_000 + 2 * self.settings.slippage_bps

    def _components(self, f: MarketFeatures) -> dict[str, float]:
        vol_scale = max(0.50, min(15.0, f.realized_vol_30s_bps * 0.50 + 0.25))
        momentum_raw = 0.50 * f.return_5s_bps + 0.32 * f.return_15s_bps + 0.18 * f.return_30s_bps
        momentum = tanh(momentum_raw / vol_scale)

        flow = 0.35 * f.flow_1s + 0.25 * f.flow_3s + 0.25 * f.flow_5s + 0.15 * f.flow_15s
        trade_flow = _clamp(flow, -1.0, 1.0)
        ofi = _clamp(0.45 * f.ofi_1s + 0.35 * f.ofi_5s + 0.20 * f.ofi_15s, -1.0, 1.0)
        depth = _clamp(0.65 * f.book_imbalance_5 + 0.35 * f.book_imbalance_10, -1.0, 1.0)

        micro_scale = max(0.025, f.spread_bps * 0.40 + 0.025)
        microprice = tanh(f.microprice_edge_bps / micro_scale)
        microprice_change = tanh(f.microprice_edge_change_bps / max(0.04, micro_scale * 0.60))

        # Aggressive flow that fails to move price is treated as absorption.
        price_response = tanh(f.return_5s_bps / vol_scale)
        opposition = -_sign(trade_flow) * price_response
        absorption_strength = max(0.0, opposition) * abs(trade_flow)
        absorption = -_sign(trade_flow) * _clamp(absorption_strength, 0.0, 1.0)

        return {
            "momentum": _clamp(momentum, -1.0, 1.0),
            "trade_flow": trade_flow,
            "ofi": ofi,
            "depth": depth,
            "microprice": _clamp(microprice, -1.0, 1.0),
            "absorption": absorption,
            "microprice_change": _clamp(microprice_change, -1.0, 1.0),
        }

    def _weighted_direction(self, f: MarketFeatures, components: dict[str, float]) -> float:
        weights = dict(self.WEIGHTS)
        if f.ofi_updates_5s < 2:
            weights.pop("ofi")
        if abs(f.microprice_edge_change_bps) < 1e-12:
            weights.pop("microprice_change")
        total = sum(weights.values())
        return sum(components[name] * weight for name, weight in weights.items()) / total

    def adaptive_horizon_s(self, f: MarketFeatures, regime: str) -> int:
        if not self.settings.adaptive_horizon_enabled:
            return int(self.settings.max_holding_s)
        if regime == "TREND":
            horizon = (self.settings.horizon_trend_strong_s
                       if f.efficiency_20s >= 0.60 and abs(f.return_15s_bps) >= 4.0
                       else self.settings.horizon_trend_s)
        elif regime == "RANGE":
            horizon = self.settings.horizon_range_s
        elif regime == "TRANSITION":
            horizon = self.settings.horizon_transition_s
        else:
            horizon = self.settings.horizon_unknown_s
        if f.realized_vol_30s_bps >= self.settings.horizon_vol_extreme_bps:
            horizon = min(horizon, 90)
        elif f.realized_vol_30s_bps >= self.settings.horizon_vol_shrink_bps:
            horizon = min(horizon, 150)
        return max(30, min(int(horizon), int(self.settings.max_holding_s)))

    def _volatility_budget(self, f: MarketFeatures, score: float, horizon_s: int) -> float:
        """A screening budget only; intentionally not described as expected return."""
        base_sigma = max(
            f.realized_vol_30s_bps,
            f.range_30s_bps / 3.0,
            f.range_5s_bps * sqrt(6.0) / 2.0,
        )
        horizon_sigma = base_sigma * sqrt(max(1.0, horizon_s / 30.0))
        quality = 0.30 + 0.70 * _clamp(score, 0.0, 1.0)
        return max(0.0, min(self.settings.max_target_bps * 2.0, horizon_sigma * quality * 0.50))

    def _barriers(self, budget_bps: float, cost_bps: float, f: MarketFeatures) -> tuple[float, float]:
        target = max(cost_bps * 1.25, budget_bps * 0.72)
        target = _clamp(target, cost_bps * 1.20, self.settings.max_target_bps)
        stop = max(cost_bps * 0.70, target * 0.50, f.realized_vol_30s_bps * 0.35)
        stop = _clamp(stop, max(0.5, cost_bps * 0.58), self.settings.max_stop_bps)
        return target, stop

    def evaluate(self, f: MarketFeatures) -> Decision:
        now_ms = self._record_price(f)
        if not f.history_ready:
            return Decision(f.symbol, "UNKNOWN", 0.0, "warming_up")
        regime = self.regimes.detect(f)
        if not isfinite(f.spread_bps) or f.spread_bps < 0:
            return Decision(f.symbol, regime, 0.0, "invalid_spread")
        if f.spread_bps > self.settings.max_spread_bps:
            return Decision(f.symbol, regime, 0.0, "spread_too_wide")
        if regime == "SHOCK":
            return Decision(f.symbol, regime, 0.0, "volatility_shock")
        if not self.regimes.has_recent_market_activity(f):
            return Decision(f.symbol, regime, 0.0, "insufficient_market_activity")

        components = self._components(f)
        direction = self._weighted_direction(f, components)
        side_sign = _sign(direction)
        score = abs(direction)
        if side_sign == 0:
            return Decision(f.symbol, regime, 0.0, "no_directional_pressure")
        side = "long" if side_sign > 0 else "short"
        signed = {name: value * side_sign for name, value in components.items()}

        # Require two genuinely different microstructure confirmations. Momentum
        # and absorption do not count as substitutes for book/queue pressure.
        confirmations = ("ofi", "microprice", "depth", "trade_flow")
        active_confirmations = [name for name in confirmations
                                if name != "ofi" or f.ofi_updates_5s >= 2]
        support_count = sum(signed[name] >= 0.10 for name in active_confirmations)
        lead_support = max(signed[name] for name in active_confirmations if name != "trade_flow")
        if regime == "TREND":
            threshold = self.settings.score_threshold_trend
        elif regime == "RANGE":
            threshold = self.settings.score_threshold_reversion
        else:
            threshold = self.settings.score_threshold_impulse
        if score < threshold or support_count < 2 or lead_support < 0.10:
            return Decision(f.symbol, regime, score, "microstructure_confirmation_incomplete")

        if regime == "TREND" and signed["momentum"] < -0.15:
            return Decision(f.symbol, regime, score, "trend_momentum_conflict")

        if regime == "RANGE":
            reversion = -_sign(f.mean_zscore_30s)
            if reversion == 0 or reversion != side_sign:
                return Decision(f.symbol, regime, score, "range_reversion_not_confirmed")
            if signed["absorption"] < 0.08 and max(signed["ofi"], signed["microprice"]) < 0.15:
                return Decision(f.symbol, regime, score, "range_absorption_not_confirmed")

        if signed["depth"] < -0.42 and signed["microprice"] < -0.30:
            if not (signed["trade_flow"] > 0.60 and signed["ofi"] > 0.55):
                return Decision(f.symbol, regime, score, "liquidity_pressure_against_signal")

        extension30 = f.range_position_30s if side_sign > 0 else 1.0 - f.range_position_30s
        extension60 = f.range_position_60s if side_sign > 0 else 1.0 - f.range_position_60s
        extension = max(_clamp(extension30, 0.0, 1.0), _clamp(extension60, 0.0, 1.0) * 0.98)
        risk_multiplier = 1.0
        entry_timing = "orderflow_confirmation"
        pullback_depth = 0.0

        # Mean-reversion entries require absorption. Directional entries near a
        # local extreme must prove an earlier impulse, an actual retracement and
        # renewed order-flow pressure; a breakout tick alone is never an entry.
        late_edge = (
            extension30 >= self.settings.rocket_late_range_pos_30s
            and extension60 >= self.settings.rocket_late_range_pos_60s
        )
        mid_edge = (
            extension30 >= self.settings.rocket_mid_range_pos_30s
            or extension60 >= self.settings.rocket_mid_range_pos_60s
        )
        if regime == "RANGE":
            entry_timing = "range_absorption"
            risk_multiplier *= 0.65
        elif late_edge:
            retest, pullback_depth = self._pullback_reclaim(f, side_sign, now_ms)
            if not retest:
                return Decision(f.symbol, regime, score, "late_move_waiting_retest")
            entry_timing = "pullback_reclaim"
            risk_multiplier *= 0.70
        elif mid_edge:
            if (side_sign * f.return_5s_bps < 0.10
                    or side_sign * f.return_15s_bps < 0.25):
                return Decision(f.symbol, regime, score, "mature_move_lacks_reclaim")
            entry_timing = "mature_move_reduced_size"
            risk_multiplier *= 0.65
        elif extension >= self.settings.extreme_entry_threshold:
            entry_timing = "developing_move_reduced_size"
            risk_multiplier *= self.settings.extreme_entry_risk_multiplier

        if regime == "TRANSITION":
            risk_multiplier *= self.settings.transition_risk_multiplier
        if f.trade_intensity_ratio >= 2.5 and signed["trade_flow"] > 0.35 and signed["ofi"] > 0.30:
            risk_multiplier *= 0.85

        horizon = self.adaptive_horizon_s(f, regime)
        budget = self._volatility_budget(f, score, horizon)
        cost = self.round_trip_cost_bps(f)
        target, stop = self._barriers(budget, cost, f)
        rationale = "+".join(name for name in active_confirmations if signed[name] >= 0.10)

        signal = Signal(
            symbol=f.symbol, side=side,
            mode=("mean_reversion_absorption" if regime == "RANGE" else
                  "ofi_microprice_momentum" if f.ofi_updates_5s >= 2 else "microprice_orderflow"),
            regime=regime, score=score,
            opportunity_bps=budget,
            target_bps=target, stop_bps=stop, round_trip_cost_bps=cost,
            rationale=rationale, entry_extension=extension,
            risk_multiplier=risk_multiplier, holding_horizon_s=horizon,
            entry_timing=entry_timing, pullback_depth_bps=pullback_depth,
        )

        research_reason = ""
        cost_multiple = max(1.0, self.settings.min_opportunity_cost_multiple)
        if budget < cost * cost_multiple:
            research_reason = "volatility_budget_below_cost"
        elif target / max(stop, 1e-9) < 1.30:
            research_reason = "reward_risk_below_minimum"
        elif target > budget * 1.20:
            research_reason = "target_exceeds_volatility_budget"
        if research_reason:
            return Decision(f.symbol, regime, score, research_reason, signal, research_only=True)
        return Decision(f.symbol, regime, score, "signal_generated", signal)

    def reprice_for_execution_cost(self, signal: Signal, actual_cost_bps: float) -> Signal | None:
        """Revalidate an already qualified signal against exact-size L2 costs."""
        actual = float(actual_cost_bps)
        if not isfinite(actual) or actual < 0:
            raise ValueError("actual_cost_bps must be finite and non-negative")
        if signal.opportunity_bps < actual * max(1.0, self.settings.min_opportunity_cost_multiple):
            return None
        target = max(actual * 1.25, signal.opportunity_bps * 0.72)
        target = _clamp(target, actual * 1.20, self.settings.max_target_bps)
        stop = max(actual * 0.70, target * 0.50)
        stop = _clamp(stop, max(0.5, actual * 0.58), self.settings.max_stop_bps)
        if target / max(stop, 1e-9) < 1.30 or target > signal.opportunity_bps * 1.20:
            return None
        return replace(signal, target_bps=target, stop_bps=stop, round_trip_cost_bps=actual)

    def with_execution_cost_estimate(self, signal: Signal, actual_cost_bps: float) -> Signal:
        repriced = self.reprice_for_execution_cost(signal, actual_cost_bps)
        if repriced is None:
            raise ValueError("execution cost erases the volatility budget")
        return repriced
