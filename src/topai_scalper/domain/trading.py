from __future__ import annotations
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

D = Decimal
TradeSide = Literal["long", "short"]
RegimeName = Literal["TREND", "RANGE", "TRANSITION", "SHOCK", "UNKNOWN"]


@dataclass(slots=True, frozen=True)
class MarketFeatures:
    symbol: str
    timestamp_ms: int
    mid: Decimal
    spread_bps: float
    flow_5s: float
    flow_15s: float
    flow_prints_5s: int
    return_5s_bps: float
    return_15s_bps: float
    return_30s_bps: float
    range_5s_bps: float
    range_30s_bps: float
    realized_vol_30s_bps: float
    efficiency_20s: float
    mean_zscore_30s: float
    book_imbalance_5: float
    book_imbalance_10: float
    microprice_edge_bps: float
    bid_depth_usd_5: float
    ask_depth_usd_5: float
    flow_prints_15s: int = 0
    trade_notional_5s: float = 0.0
    trade_notional_15s: float = 0.0
    range_position_30s: float = 0.5
    range_position_60s: float = 0.5
    range_position_120s: float = 0.5
    history_ready: bool = True
    received_monotonic_ms: int = 0
    # Additional event-level microstructure features. Defaults preserve old
    # fixtures and allow historical feature snapshots to be replayed.
    flow_1s: float = 0.0
    flow_3s: float = 0.0
    flow_prints_1s: int = 0
    trade_notional_1s: float = 0.0
    ofi_1s: float = 0.0
    ofi_5s: float = 0.0
    ofi_15s: float = 0.0
    ofi_updates_5s: int = 0
    microprice_edge_change_bps: float = 0.0
    depth_imbalance_change: float = 0.0
    trade_intensity_ratio: float = 1.0

    def to_dict(self) -> dict[str, float | int | str | bool]:
        return {
            "symbol": self.symbol, "timestamp_ms": self.timestamp_ms, "mid": str(self.mid),
            "spread_bps": self.spread_bps, "flow_1s": self.flow_1s,
            "flow_3s": self.flow_3s, "flow_5s": self.flow_5s, "flow_15s": self.flow_15s,
            "flow_prints_1s": self.flow_prints_1s,
            "flow_prints_5s": self.flow_prints_5s,
            "flow_prints_15s": self.flow_prints_15s,
            "trade_notional_1s": self.trade_notional_1s,
            "trade_notional_5s": self.trade_notional_5s,
            "trade_notional_15s": self.trade_notional_15s,
            "trade_intensity_ratio": self.trade_intensity_ratio,
            "return_5s_bps": self.return_5s_bps,
            "return_15s_bps": self.return_15s_bps, "return_30s_bps": self.return_30s_bps,
            "range_5s_bps": self.range_5s_bps, "range_30s_bps": self.range_30s_bps,
            "realized_vol_30s_bps": self.realized_vol_30s_bps, "efficiency_20s": self.efficiency_20s,
            "mean_zscore_30s": self.mean_zscore_30s, "book_imbalance_5": self.book_imbalance_5,
            "book_imbalance_10": self.book_imbalance_10, "microprice_edge_bps": self.microprice_edge_bps,
            "bid_depth_usd_5": self.bid_depth_usd_5, "ask_depth_usd_5": self.ask_depth_usd_5,
            "ofi_1s": self.ofi_1s, "ofi_5s": self.ofi_5s, "ofi_15s": self.ofi_15s,
            "ofi_updates_5s": self.ofi_updates_5s,
            "microprice_edge_change_bps": self.microprice_edge_change_bps,
            "depth_imbalance_change": self.depth_imbalance_change,
            "range_position_30s": self.range_position_30s,
            "range_position_60s": self.range_position_60s,
            "range_position_120s": self.range_position_120s,
            "history_ready": self.history_ready,
            "received_monotonic_ms": self.received_monotonic_ms,
        }


@dataclass(slots=True, frozen=True)
class Signal:
    symbol: str
    side: TradeSide
    mode: str
    regime: RegimeName
    score: float
    # Volatility-scaled move budget used for screening; not a calibrated forecast.
    opportunity_bps: float
    target_bps: float
    stop_bps: float
    round_trip_cost_bps: float
    rationale: str
    entry_extension: float = 0.5
    risk_multiplier: float = 1.0
    holding_horizon_s: int = 180
    entry_timing: str = "orderflow_confirmation"
    pullback_depth_bps: float = 0.0


@dataclass(slots=True, frozen=True)
class Decision:
    symbol: str
    regime: RegimeName
    score: float
    reason: str
    signal: Signal | None = None
    research_only: bool = False


@dataclass(slots=True)
class Position:
    symbol: str
    side: TradeSide
    qty: Decimal
    entry_price: Decimal
    entry_fee: Decimal
    opened_monotonic: float
    opened_utc: str
    mode: str
    regime: str
    signal_score: float
    target_bps: float
    stop_bps: float
    round_trip_cost_bps: float
    entry_features: dict = field(default_factory=dict)
    best_favorable_price: Decimal | None = None
    worst_adverse_price: Decimal | None = None
    mfe_bps: float = 0.0
    mae_bps: float = 0.0
    last_favorable_monotonic: float = 0.0
    mfe_60s_bps: float | None = None
    mfe_120s_bps: float | None = None
    mfe_180s_bps: float | None = None
    mfe_300s_bps: float | None = None
    holding_horizon_s: int = 180
    entry_timing: str = "orderflow_confirmation"
    pullback_depth_bps: float = 0.0


@dataclass(slots=True, frozen=True)
class ClosedTrade:
    symbol: str
    side: str
    qty: Decimal
    entry_price: Decimal
    exit_price: Decimal
    gross_pnl: Decimal
    fees: Decimal
    net_pnl: Decimal
    opened_utc: str
    closed_utc: str
    duration_s: float
    reason: str
    mode: str
    regime: str
    signal_score: float
    target_bps: float
    stop_bps: float
    round_trip_cost_bps: float
    mfe_bps: float
    mae_bps: float
    mfe_60s_bps: float | None
    mfe_120s_bps: float | None
    mfe_180s_bps: float | None
    entry_features: dict
    holding_horizon_s: int = 180
    mfe_300s_bps: float | None = None
    entry_timing: str = "orderflow_confirmation"
    pullback_depth_bps: float = 0.0
