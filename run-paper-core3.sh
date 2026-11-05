#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

# V21 microstructure PAPER experiment (three-symbol profile) for BTCUSDT, ETHUSDT and SOLUSDT.
# All three markets are monitored; portfolio limits are shared across symbols.
# The 12% aggregate notional cap is divided by a 4% per-symbol cap.
# Per-trade cash risk remains 0.05% of initial/current balance (before model/fill error).
export SYMBOLS="BTCUSDT,ETHUSDT,SOLUSDT"
export BYBIT_CATEGORY="linear"
export UNIVERSE_ENABLED="false"
export UNIVERSE_EXTRA_COUNT="0"
export ORDERBOOK_DEPTH="50"

export PAPER_BALANCE="10000"
export RISK_PER_TRADE_PCT="0.0005"
export MAX_POSITION_EXPOSURE_PCT="0.04"
export MAX_TOTAL_EXPOSURE_PCT="0.12"
export MAX_POSITIONS="3"
export MAX_SAME_DIRECTION_POSITIONS="3"
export DAILY_LOSS_LIMIT_PCT="0.01"

export MAX_SPREAD_BPS="5.0"
export MAX_BOOK_AGE_S="2.5"
export MAKER_SHADOW_ENABLED="true"
export MAKER_PROBE_COOLDOWN_S="15"
export MIN_FLOW_PRINTS_5S="3"
export MIN_FLOW_PRINTS_15S="6"
export BOOK_OPPOSITION_THRESHOLD="0.10"
export MICRO_OPPOSITION_THRESHOLD_BPS="0.15"
export STORE_RAW_TRADES="true"
export MAX_RAW_TRADES="500000"
export HEALTH_INTERVAL_S="3600"
export DATABASE_PATH="data/topai_v21_core3_paper.sqlite3"
export LOG_LEVEL="INFO"

exec ./run.sh
