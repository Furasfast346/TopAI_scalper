#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

# V21 microstructure PAPER experiment (BTC-only profile) on BTCUSDT.
# Exported values take precedence over values loaded from .env.
export SYMBOLS="BTCUSDT"
export BYBIT_CATEGORY="linear"
export UNIVERSE_ENABLED="false"
export UNIVERSE_EXTRA_COUNT="0"
export ORDERBOOK_DEPTH="50"
export MAX_POSITIONS="1"
export MAX_SAME_DIRECTION_POSITIONS="1"
export MAX_POSITION_EXPOSURE_PCT="0.05"
export MAX_TOTAL_EXPOSURE_PCT="0.05"
export DAILY_LOSS_LIMIT_PCT="0.01"
export MAKER_SHADOW_ENABLED="false"
export STORE_RAW_TRADES="true"
export MAX_RAW_TRADES="500000"
export HEALTH_INTERVAL_S="900"
export DATABASE_PATH="data/topai_v21_btc_paper.sqlite3"

exec ./run.sh
