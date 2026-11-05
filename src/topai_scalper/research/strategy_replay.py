from __future__ import annotations

import argparse
import bisect
import json
import sqlite3
import statistics
from collections import Counter, defaultdict
from dataclasses import fields
from decimal import Decimal
from pathlib import Path

from topai_scalper.application.strategy import StrategyEngine
from topai_scalper.config import Settings
from topai_scalper.domain.trading import MarketFeatures


def _to_features(raw: dict) -> MarketFeatures:
    allowed = {item.name for item in fields(MarketFeatures)}
    payload = {key: value for key, value in raw.items() if key in allowed}
    payload["mid"] = Decimal(str(payload["mid"]))
    return MarketFeatures(**payload)


def _feature_rows(conn: sqlite3.Connection, session_id: int) -> tuple[list[sqlite3.Row], str]:
    """Read one canonical feature record, supporting legacy diagnostic exports.

    V21 stores full feature JSON in market_observations and a compact decision
    ledger in trade_decisions. Some user-created diagnostic exports retained
    the JSON in trade_decisions only, so this reader supports both layouts.
    """
    obs_columns = {row[1] for row in conn.execute("PRAGMA table_info(market_observations)")}
    if "features_json" in obs_columns:
        rows = conn.execute(
            "SELECT symbol,ts,mid,features_json FROM market_observations "
            "WHERE session_id=? AND features_json IS NOT NULL AND features_json!='{}' "
            "ORDER BY symbol,ts,id", (session_id,),
        ).fetchall()
        if rows:
            return rows, "market_observations.features_json"

    decision_columns = {row[1] for row in conn.execute("PRAGMA table_info(trade_decisions)")}
    if "features_json" in decision_columns:
        rows = conn.execute(
            "SELECT symbol,ts,NULL AS mid,features_json FROM trade_decisions "
            "WHERE session_id=? AND features_json IS NOT NULL AND features_json!='{}' "
            "ORDER BY symbol,ts,id", (session_id,),
        ).fetchall()
        if rows:
            return rows, "trade_decisions.features_json (legacy diagnostic export)"
    return [], "no feature JSON available"


def run_replay(db_path: str, session_id: int | None = None) -> str:
    path = Path(db_path)
    if not path.exists():
        return f"Database not found: {path}"
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    session = None
    if session_id is None:
        session = conn.execute("SELECT id FROM sessions ORDER BY id DESC LIMIT 1").fetchone()
        if session is None:
            conn.close()
            return "No session found in database."
        session_id = int(session["id"])

    rows, source = _feature_rows(conn, session_id)
    raw_trade_count = 0
    try:
        raw_trade_count = int(conn.execute(
            "SELECT COUNT(*) FROM raw_public_trades"
        ).fetchone()[0])
    except sqlite3.OperationalError:
        pass
    conn.close()

    strategy = StrategyEngine(Settings())
    reasons: Counter[str] = Counter()
    symbols: dict[str, list[tuple[int, float]]] = defaultdict(list)
    feature_event_coverage: list[bool] = []
    candidate_rows: list[tuple[str, int, float, str, float, float, float, bool, str]] = []
    parse_errors = 0
    dedup: dict[tuple[str, int], tuple[dict, float]] = {}

    for row in rows:
        try:
            raw = json.loads(row["features_json"])
            ts = int(raw.get("timestamp_ms") or 0)
            mid = float(row["mid"] or raw.get("mid") or 0)
            symbol = str(raw.get("symbol") or row["symbol"])
            if ts > 0 and mid > 0:
                dedup[(symbol, ts)] = (raw, mid)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            parse_errors += 1

    # Strategy state is per symbol. Sorting symbol then timestamp makes the
    # pullback/reclaim history causal without cross-symbol contamination.
    for (symbol, ts), (raw, mid) in sorted(dedup.items(), key=lambda item: (item[0][0], item[0][1])):
        try:
            features = _to_features(raw)
            symbols[symbol].append((ts, mid))
            feature_event_coverage.append("ofi_updates_5s" in raw and int(raw.get("ofi_updates_5s", 0)) > 0)
            decision = strategy.evaluate(features)
            reasons[decision.reason] += 1
            if decision.signal is not None:
                signal = decision.signal
                candidate_rows.append((
                    symbol, ts, mid, signal.side, signal.score,
                    signal.opportunity_bps, signal.round_trip_cost_bps,
                    decision.research_only, signal.entry_timing,
                ))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            parse_errors += 1

    intervals: list[float] = []
    symbol_times: dict[str, list[int]] = {}
    for symbol, points in symbols.items():
        points.sort(key=lambda x: x[0])
        symbol_times[symbol] = [x[0] for x in points]
        intervals.extend((points[i][0] - points[i - 1][0]) / 1000.0
                         for i in range(1, len(points)) if points[i][0] > points[i - 1][0])
    median_interval = statistics.median(intervals) if intervals else None
    ofi_coverage = (sum(feature_event_coverage) / len(feature_event_coverage) * 100
                    if feature_event_coverage else 0.0)

    # Collapse repeated snapshots of the same side into signal episodes.
    episodes: list[tuple[str, int, float, str, float, float, float, bool, str]] = []
    last: dict[str, tuple[str, int]] = {}
    for item in sorted(candidate_rows, key=lambda x: (x[0], x[1])):
        symbol, ts, _mid, side, *_ = item
        previous = last.get(symbol)
        if previous is None or previous[0] != side or ts - previous[1] > 5_000:
            episodes.append(item)
        last[symbol] = (side, ts)

    research_only_snapshots = sum(1 for item in candidate_rows if item[7])
    tradable_snapshots = len(candidate_rows) - research_only_snapshots
    research_only_episodes = sum(1 for item in episodes if item[7])
    non_research_episodes = len(episodes) - research_only_episodes

    horizons = (10, 30, 60, 120, 180, 300)
    future: dict[int, list[tuple[float, float, float, float]]] = defaultdict(list)
    for symbol, ts, mid, side, score, move_budget, cost, research_only, timing in episodes:
        points = symbols.get(symbol, [])
        times = symbol_times.get(symbol, [])
        if not points:
            continue
        start = bisect.bisect_right(times, ts)
        end = bisect.bisect_right(times, ts + max(horizons) * 1000)
        after = points[start:end]
        sign = 1.0 if side == "long" else -1.0
        for horizon in horizons:
            stop_ts = ts + horizon * 1000
            upto = bisect.bisect_right(times, stop_ts, start, end)
            window = points[start:upto]
            if not window or stop_ts - window[-1][0] > 8_000:
                continue
            returns = [((price / mid) - 1.0) * 10_000 * sign for _, price in window]
            endpoint = returns[-1]
            mfe = max(0.0, max(returns))
            mae = max(0.0, -min(returns))
            future[horizon].append((endpoint, mfe, mae, cost))

    symbols_text = ", ".join(f"{symbol}={len(points)}" for symbol, points in sorted(symbols.items()))
    lines = [
        f"TopAI V21 strategy replay — source session {session_id}",
        "DIAGNOSTIC ONLY; this is not a fill-accurate backtest or profit estimate.",
        f"Feature source: {source}",
        f"Feature rows: {sum(map(len, symbols.values()))}; parse errors: {parse_errors}; raw public trades retained: {raw_trade_count}",
        f"Symbols / rows: {symbols_text or 'none'}",
        f"Median snapshot interval: {median_interval:.2f}s" if median_interval is not None else "Median snapshot interval: n/a",
        f"Snapshots with non-zero event-OFI updates: {ofi_coverage:.1f}%",
        "Note: older V20 snapshots do not contain received_monotonic_ms. The replay uses exchange timestamp_ms and may underrepresent local receive-time continuity.",
        "",
        "Decision reasons:",
    ]
    total = sum(reasons.values())
    for reason, count in reasons.most_common():
        pct = count / total * 100 if total else 0.0
        lines.append(f"  {reason}: {count} ({pct:.1f}%)")
    lines += [
        "",
        f"Candidate snapshots: {len(candidate_rows)}; distinct episodes: {len(episodes)}",
        f"Research-only candidate snapshots: {research_only_snapshots}; non-research candidate snapshots: {tradable_snapshots}; research-only episodes: {research_only_episodes}; non-research episodes: {non_research_episodes}",
        "Entry timing among candidate snapshots:",
    ]
    timing_counts = Counter(item[8] for item in candidate_rows)
    lines.extend(f"  {name}: {count}" for name, count in timing_counts.most_common())
    if future:
        lines += ["", "Forward path after signal episodes (mid snapshots; bps):",
                  "Horizon | n | avg endpoint | avg MFE | avg MAE | MFE >= cost"]
        for horizon in horizons:
            values = future.get(horizon, [])
            if not values:
                continue
            n = len(values)
            avg_end = sum(x[0] for x in values) / n
            avg_mfe = sum(x[1] for x in values) / n
            avg_mae = sum(x[2] for x in values) / n
            mfe_above_cost = sum(1 for x in values if x[1] >= x[3]) / n * 100
            lines.append(f"{horizon:>3}s | {n} | {avg_end:+.2f} | {avg_mfe:.2f} | {avg_mae:.2f} | {mfe_above_cost:.1f}%")
    else:
        lines.append("No candidate episodes were found, so no forward MFE/MAE estimate is available.")
    lines += [
        "",
        "Limits: snapshots are sparse and can miss intrawindow extremes; no bid/ask fills, exact L2 VWAP, latency, queue priority, stop ordering or funding are simulated. A positive mid-price path does not establish executable edge.",
        "Use this diagnostic to find decision bottlenecks only. Validate profitability on multiple unseen PAPER sessions and event-level replay.",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay V21 strategy logic against saved market feature snapshots")
    parser.add_argument("database", nargs="?", default="data/topai_v21_core3_paper.sqlite3")
    parser.add_argument("--session-id", type=int, default=None)
    args = parser.parse_args()
    print(run_replay(args.database, args.session_id))


if __name__ == "__main__":
    main()
