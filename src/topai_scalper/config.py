from __future__ import annotations

import os
import re
from math import isfinite
from dataclasses import dataclass
from pathlib import Path


def _load_dotenv(path: str = ".env") -> None:
    file = Path(path)
    if not file.exists():
        return
    for raw in file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def _float(name: str, default: float, low: float, high: float) -> float:
    value = float(os.getenv(name, str(default)))
    if not isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name} must be a finite number between {low} and {high}")
    return value


def _int(name: str, default: int, low: int, high: int) -> int:
    value = int(os.getenv(name, str(default)))
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean")


def _log_level() -> str:
    value = os.getenv("LOG_LEVEL", "INFO").upper()
    if value not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ValueError("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL")
    return value


@dataclass(frozen=True, slots=True)
class Settings:
    # This release intentionally has no live execution mode or private API fields.
    symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
    universe_enabled: bool = True
    universe_extra_count: int = 20
    universe_min_turnover_24h_usd: float = 5_000_000.0
    universe_max_spread_bps: float = 5.0
    universe_http_timeout_s: float = 10.0
    category: str = "linear"
    orderbook_depth: int = 50
    paper_balance: float = 10_000.0
    fee_rate: float = 0.00055
    slippage_bps: float = 1.5
    max_spread_bps: float = 5.0
    max_book_age_s: float = 2.5
    risk_per_trade_pct: float = 0.0005
    max_position_exposure_pct: float = 0.10
    max_total_exposure_pct: float = 0.20
    daily_loss_limit_pct: float = 0.02
    max_positions: int = 2
    max_same_direction_positions: int = 2
    min_notional: float = 10.0
    cooldown_s: float = 12.0
    loss_reentry_cooldown_s: float = 120.0
    no_progress_reentry_cooldown_s: float = 180.0
    post_loss_symbol_cooldown_s: float = 90.0
    transition_risk_multiplier: float = 0.50
    extreme_entry_threshold: float = 0.90
    extreme_entry_risk_multiplier: float = 0.50
    fast_failure_after_s: float = 60.0
    fast_failure_progress_quiet_s: float = 25.0
    fast_failure_mfe_cost_multiple: float = 0.45
    fast_failure_adverse_cost_multiple: float = 0.35
    max_consecutive_losses: int = 6
    circuit_breaker_s: float = 1800.0
    snapshot_interval_s: float = 1.0
    feature_eval_interval_s: float = 0.25
    health_interval_s: float = 900.0
    db_path: str = "data/topai_v21_core3_paper.sqlite3"
    store_raw_trades: bool = True
    max_raw_trades: int = 500_000
    log_level: str = "INFO"
    telegram_token: str = ""
    telegram_chat_id: str = ""
    # Strategy controls. These are starting hypotheses, not optimized parameters.
    trend_efficiency_min: float = 0.32
    trend_return_min_bps: float = 1.5
    score_threshold_trend: float = 0.38
    score_threshold_impulse: float = 0.44
    score_threshold_reversion: float = 0.48
    min_opportunity_cost_multiple: float = 1.30
    take_profit_cost_multiple: float = 1.60
    stop_cost_multiple: float = 2.10
    max_target_bps: float = 55.0
    max_stop_bps: float = 50.0
    max_realized_vol_bps: float = 45.0
    early_stale_after_s: float = 75.0
    early_stale_progress_quiet_s: float = 35.0
    max_holding_s: float = 300.0
    adaptive_horizon_enabled: bool = True
    horizon_trend_s: int = 240
    horizon_trend_strong_s: int = 300
    horizon_range_s: int = 240
    horizon_transition_s: int = 120
    horizon_unknown_s: int = 180
    horizon_vol_shrink_bps: float = 15.0
    horizon_vol_extreme_bps: float = 25.0
    maker_shadow_enabled: bool = True
    maker_fee_rate: float = 0.00020
    maker_order_ttl_s: float = 5.0
    maker_queue_ahead_multiplier: float = 1.0
    maker_probe_cooldown_s: float = 15.0
    min_flow_prints_5s: int = 3
    min_flow_prints_15s: int = 6
    book_opposition_threshold: float = 0.10
    micro_opposition_threshold_bps: float = 0.15
    trailing_activation_cost_multiple: float = 1.35
    trailing_distance_cost_multiple: float = 0.25
    trailing_profit_lock_cost_multiple: float = 1.10
    # Stateful impulse timing: avoid buying/selling an exhausted short-term move.
    rocket_state_ttl_s: float = 90.0
    rocket_min_impulse_bps: float = 2.0
    rocket_pullback_min_bps: float = 1.5
    rocket_pullback_fraction: float = 0.18
    rocket_pullback_max_fraction: float = 0.65
    rocket_reclaim_min_5s_bps: float = 0.50
    rocket_reclaim_min_15s_bps: float = 1.00
    rocket_late_range_pos_30s: float = 0.92
    rocket_late_range_pos_60s: float = 0.88
    rocket_mid_range_pos_30s: float = 0.88
    rocket_mid_range_pos_60s: float = 0.80

    @classmethod
    def from_env(cls) -> "Settings":
        _load_dotenv()
        symbols = tuple(dict.fromkeys(
            item.strip().upper() for item in os.getenv("SYMBOLS", "BTCUSDT,ETHUSDT,SOLUSDT").split(",")
            if item.strip()
        ))
        if not symbols:
            raise ValueError("SYMBOLS must contain at least one symbol")
        invalid_symbols = [symbol for symbol in symbols if re.fullmatch(r"[A-Z0-9]{2,30}", symbol) is None]
        if invalid_symbols:
            raise ValueError(f"SYMBOLS contains invalid Bybit symbol(s): {', '.join(invalid_symbols)}")
        category = os.getenv("BYBIT_CATEGORY", "linear").lower()
        if category not in {"spot", "linear", "inverse"}:
            raise ValueError("BYBIT_CATEGORY must be spot, linear or inverse")
        # Keep all limits explicit. There is deliberately no LIVE/REAL mode.
        return cls(
            symbols=symbols,
            category=category,
            universe_enabled=_bool("UNIVERSE_ENABLED", True),
            universe_extra_count=_int("UNIVERSE_EXTRA_COUNT", 20, 0, 100),
            universe_min_turnover_24h_usd=_float("UNIVERSE_MIN_TURNOVER_24H_USD", 5_000_000, 0, 1e12),
            universe_max_spread_bps=_float("UNIVERSE_MAX_SPREAD_BPS", 5.0, 0.1, 100),
            universe_http_timeout_s=_float("UNIVERSE_HTTP_TIMEOUT_S", 10, 1, 60),
            orderbook_depth=_int("ORDERBOOK_DEPTH", 50, 1, 1000),
            paper_balance=_float("PAPER_BALANCE", 10_000, 100, 1e12),
            fee_rate=_float("TAKER_FEE_RATE", 0.00055, 0, 0.02),
            slippage_bps=_float("SLIPPAGE_BPS", 1.5, 0, 100),
            max_spread_bps=_float("MAX_SPREAD_BPS", 5.0, 0.1, 100),
            max_book_age_s=_float("MAX_BOOK_AGE_S", 2.5, 0.1, 30),
            risk_per_trade_pct=_float("RISK_PER_TRADE_PCT", 0.0005, 0.0001, 0.01),
            max_position_exposure_pct=_float("MAX_POSITION_EXPOSURE_PCT", 0.10, 0.01, 1),
            max_total_exposure_pct=_float("MAX_TOTAL_EXPOSURE_PCT", 0.20, 0.01, 1),
            daily_loss_limit_pct=_float("DAILY_LOSS_LIMIT_PCT", 0.02, 0.001, 0.5),
            max_positions=_int("MAX_POSITIONS", 2, 1, 20),
            max_same_direction_positions=_int("MAX_SAME_DIRECTION_POSITIONS", 2, 1, 20),
            min_notional=_float("MIN_NOTIONAL", 10, 1, 100_000),
            cooldown_s=_float("COOLDOWN_S", 12, 0, 3600),
            loss_reentry_cooldown_s=_float("LOSS_REENTRY_COOLDOWN_S", 120, 0, 3600),
            no_progress_reentry_cooldown_s=_float("NO_PROGRESS_REENTRY_COOLDOWN_S", 180, 0, 3600),
            post_loss_symbol_cooldown_s=_float("POST_LOSS_SYMBOL_COOLDOWN_S", 90, 0, 3600),
            transition_risk_multiplier=_float("TRANSITION_RISK_MULTIPLIER", 0.50, 0.1, 1.0),
            extreme_entry_threshold=_float("EXTREME_ENTRY_THRESHOLD", 0.90, 0.5, 1.0),
            extreme_entry_risk_multiplier=_float("EXTREME_ENTRY_RISK_MULTIPLIER", 0.50, 0.1, 1.0),
            fast_failure_after_s=_float("FAST_FAILURE_AFTER_S", 60, 15, 600),
            fast_failure_progress_quiet_s=_float("FAST_FAILURE_PROGRESS_QUIET_S", 25, 5, 300),
            fast_failure_mfe_cost_multiple=_float("FAST_FAILURE_MFE_COST_MULTIPLE", 0.45, 0.05, 2.0),
            fast_failure_adverse_cost_multiple=_float("FAST_FAILURE_ADVERSE_COST_MULTIPLE", 0.35, 0.05, 2.0),
            max_consecutive_losses=_int("MAX_CONSECUTIVE_LOSSES", 6, 1, 100),
            circuit_breaker_s=_float("CIRCUIT_BREAKER_S", 1800, 10, 86400),
            snapshot_interval_s=_float("SNAPSHOT_INTERVAL_S", 1.0, 0.25, 60),
            feature_eval_interval_s=_float("FEATURE_EVAL_INTERVAL_S", 0.25, 0.02, 2.0),
            health_interval_s=_float("HEALTH_INTERVAL_S", 900, 30, 86400),
            db_path=os.getenv("DATABASE_PATH", "data/topai_v21_core3_paper.sqlite3"),
            store_raw_trades=_bool("STORE_RAW_TRADES", True),
            max_raw_trades=_int("MAX_RAW_TRADES", 500_000, 10_000, 20_000_000),
            log_level=_log_level(),
            telegram_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            trend_efficiency_min=_float("TREND_EFFICIENCY_MIN", 0.32, 0.05, 0.95),
            trend_return_min_bps=_float("TREND_RETURN_MIN_BPS", 1.5, 0.1, 100),
            score_threshold_trend=_float("SCORE_THRESHOLD_TREND", 0.38, 0.05, 0.95),
            score_threshold_impulse=_float("SCORE_THRESHOLD_IMPULSE", 0.44, 0.05, 0.95),
            score_threshold_reversion=_float("SCORE_THRESHOLD_REVERSION", 0.48, 0.05, 0.95),
            min_opportunity_cost_multiple=_float("MIN_OPPORTUNITY_COST_MULTIPLE", 1.30, 1, 5),
            take_profit_cost_multiple=_float("TAKE_PROFIT_COST_MULTIPLE", 1.60, 1, 5),
            stop_cost_multiple=_float("STOP_COST_MULTIPLE", 2.10, 1, 8),
            max_target_bps=_float("MAX_TARGET_BPS", 55, 5, 500),
            max_stop_bps=_float("MAX_STOP_BPS", 50, 5, 500),
            max_realized_vol_bps=_float("MAX_REALIZED_VOL_BPS", 45, 1, 500),
            early_stale_after_s=_float("EARLY_STALE_AFTER_S", 75, 15, 600),
            early_stale_progress_quiet_s=_float("EARLY_STALE_PROGRESS_QUIET_S", 35, 5, 300),
            max_holding_s=_float("MAX_HOLDING_S", 300, 30, 3600),
            adaptive_horizon_enabled=_bool("ADAPTIVE_HORIZON_ENABLED", True),
            horizon_trend_s=_int("HORIZON_TREND_S", 240, 30, 3600),
            horizon_trend_strong_s=_int("HORIZON_TREND_STRONG_S", 300, 30, 3600),
            horizon_range_s=_int("HORIZON_RANGE_S", 240, 30, 3600),
            horizon_transition_s=_int("HORIZON_TRANSITION_S", 120, 30, 3600),
            horizon_unknown_s=_int("HORIZON_UNKNOWN_S", 180, 30, 3600),
            horizon_vol_shrink_bps=_float("HORIZON_VOL_SHRINK_BPS", 15, 1, 500),
            horizon_vol_extreme_bps=_float("HORIZON_VOL_EXTREME_BPS", 25, 1, 500),
            maker_shadow_enabled=_bool("MAKER_SHADOW_ENABLED", True),
            maker_fee_rate=_float("MAKER_FEE_RATE", 0.00020, 0, 0.02),
            maker_order_ttl_s=_float("MAKER_ORDER_TTL_S", 5, 0.5, 60),
            maker_queue_ahead_multiplier=_float("MAKER_QUEUE_AHEAD_MULTIPLIER", 1.0, 0.5, 10),
            maker_probe_cooldown_s=_float("MAKER_PROBE_COOLDOWN_S", 15.0, 1, 600),
            min_flow_prints_5s=_int("MIN_FLOW_PRINTS_5S", 3, 1, 100),
            min_flow_prints_15s=_int("MIN_FLOW_PRINTS_15S", 6, 1, 300),
            book_opposition_threshold=_float("BOOK_OPPOSITION_THRESHOLD", 0.10, 0.01, 0.9),
            micro_opposition_threshold_bps=_float("MICRO_OPPOSITION_THRESHOLD_BPS", 0.15, 0.01, 10),
            trailing_activation_cost_multiple=_float("TRAILING_ACTIVATION_COST_MULTIPLE", 1.35, 0.5, 5),
            trailing_distance_cost_multiple=_float("TRAILING_DISTANCE_COST_MULTIPLE", 0.25, 0.05, 3),
            trailing_profit_lock_cost_multiple=_float("TRAILING_PROFIT_LOCK_COST_MULTIPLE", 1.10, 0.5, 5),
            rocket_state_ttl_s=_float("ROCKET_STATE_TTL_S", 90, 15, 600),
            rocket_min_impulse_bps=_float("ROCKET_MIN_IMPULSE_BPS", 2.0, 0.5, 20),
            rocket_pullback_min_bps=_float("ROCKET_PULLBACK_MIN_BPS", 1.5, 0.5, 20),
            rocket_pullback_fraction=_float("ROCKET_PULLBACK_FRACTION", 0.18, 0.05, 0.5),
            rocket_pullback_max_fraction=_float("ROCKET_PULLBACK_MAX_FRACTION", 0.65, 0.2, 0.95),
            rocket_reclaim_min_5s_bps=_float("ROCKET_RECLAIM_MIN_5S_BPS", 0.50, 0.1, 10),
            rocket_reclaim_min_15s_bps=_float("ROCKET_RECLAIM_MIN_15S_BPS", 1.00, 0.1, 20),
            rocket_late_range_pos_30s=_float("ROCKET_LATE_RANGE_POS_30S", 0.92, 0.7, 0.999),
            rocket_late_range_pos_60s=_float("ROCKET_LATE_RANGE_POS_60S", 0.88, 0.7, 0.999),
            rocket_mid_range_pos_30s=_float("ROCKET_MID_RANGE_POS_30S", 0.88, 0.6, 0.99),
            rocket_mid_range_pos_60s=_float("ROCKET_MID_RANGE_POS_60S", 0.80, 0.6, 0.99),
        )
