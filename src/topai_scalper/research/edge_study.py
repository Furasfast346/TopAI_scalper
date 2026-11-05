from __future__ import annotations

import argparse
import bisect
import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass


@dataclass(slots=True)
class Sample:
    mode: str
    symbol: str
    horizon_s: int
    end_bps: float
    mfe_bps: float
    mae_bps: float
    cost_bps: float
    target_reference_bps: float
    opened: bool


def _safe_float(value: object, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def run_study(db_path: str, session_id: int | None, fee_rate: float, slippage_bps: float) -> str:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    if session_id is None:
        row = conn.execute("SELECT id FROM sessions ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            conn.close()
            return "No session data found."
        session_id = int(row["id"])
    rows = conn.execute(
        "SELECT symbol,ts,mid,features_json,candidate_side,candidate_mode,regime,decision,accepted "
        "FROM market_observations WHERE session_id=? ORDER BY symbol,ts,id",
        (session_id,),
    ).fetchall()
    conn.close()

    by_symbol: dict[str, list[tuple[int, float, dict]]] = defaultdict(list)
    for row in rows:
        try:
            features = json.loads(row["features_json"])
            ts = int(features.get("timestamp_ms") or 0)
            mid = _safe_float(row["mid"] or features.get("mid"))
            if ts > 0 and mid > 0:
                by_symbol[row["symbol"]].append((ts, mid, dict(row)))
        except (TypeError, ValueError, KeyError, json.JSONDecodeError):
            continue

    horizons = (10, 30, 60, 120, 180, 240, 300)
    samples: list[Sample] = []
    candidate_count = 0
    fee_and_slippage = 2 * fee_rate * 10_000 + 2 * slippage_bps

    for symbol, points in by_symbol.items():
        points.sort(key=lambda item: item[0])
        timestamps = [point[0] for point in points]
        episodes: list[tuple[int, float, dict]] = []
        previous_key: tuple[object, object] | None = None
        last_candidate_ts = -10**18
        for point in points:
            ts, _mid, meta = point
            key = (meta.get("candidate_side"), meta.get("candidate_mode"))
            if key[0] in {"long", "short"}:
                if key != previous_key or ts - last_candidate_ts > 5_000:
                    episodes.append(point)
                previous_key = key
                last_candidate_ts = ts
            elif ts - last_candidate_ts > 5_000:
                previous_key = None
        candidate_count += len(episodes)

        for ts, mid, meta in episodes:
            side = meta.get("candidate_side")
            if side not in {"long", "short"}:
                continue
            mode = str(meta.get("candidate_mode") or "unknown")
            features = json.loads(meta["features_json"])
            sign = 1.0 if side == "long" else -1.0
            cost = max(0.0, _safe_float(features.get("spread_bps"))) + fee_and_slippage
            # Reference target only: same rough cost multiple as the current strategy.
            # This is not reconstructed from the eventual size-aware execution fill.
            target_ref = cost * 1.60
            start_idx = bisect.bisect_right(timestamps, ts)

            for horizon in horizons:
                target_ts = ts + horizon * 1000
                end_idx = bisect.bisect_right(timestamps, target_ts, lo=start_idx) - 1
                if end_idx < start_idx:
                    continue
                end_ts, end_mid, _ = points[end_idx]
                if target_ts - end_ts > 8_000 or mid <= 0:
                    continue

                # Forward path uses only snapshots observed at or before the horizon.
                # MFE/MAE and endpoint are side-adjusted mark-price diagnostics.
                future_mids = [point[1] for point in points[start_idx:end_idx + 1]]
                if not future_mids:
                    continue
                returns = [((future_mid / mid) - 1.0) * 10_000 * sign for future_mid in future_mids]
                end_bps = ((end_mid / mid) - 1.0) * 10_000 * sign
                mfe = max(0.0, max(returns))
                mae = max(0.0, -min(returns))
                samples.append(Sample(
                    mode=mode, symbol=symbol, horizon_s=horizon, end_bps=end_bps,
                    mfe_bps=mfe, mae_bps=mae, cost_bps=cost,
                    target_reference_bps=target_ref, opened=bool(meta.get("accepted", 0)),
                ))

    if not samples:
        return (f"Edge study — session {session_id}\nNo usable candidate samples yet. "
                "Let the bot collect market observations.")

    grouped: dict[tuple[str, int, bool], list[Sample]] = defaultdict(list)
    for sample in samples:
        grouped[(sample.mode, sample.horizon_s, sample.opened)].append(sample)

    lines = [
        f"TopAI v21.0.0 forward-path study — session {session_id}",
        "DIAGNOSTIC ONLY — not an executable backtest or realized PnL simulation.",
        "Forward MFE/MAE are calculated from mid-price snapshots after each candidate; no bid/ask fills, size impact, stops, funding or queue priority are simulated.",
        "Cost is a base estimate: spread + two taker fees + two slippage legs. Size-dependent L2 impact is not reconstructed.",
        "Reference target = 1.60x base cost; it is a comparison threshold, not the actual size-repriced target of the later trade.",
        "Repeated candidate snapshots are collapsed into episodes; opened and blocked episodes are shown separately.",
        f"Candidate episodes: {candidate_count} | usable forward labels: {len(samples)}",
        "",
        "Mode | horizon | opened | n | avg end bps | avg MFE | avg MAE | MFE>cost | MFE>=ref target",
        "---|---:|:---:|---:|---:|---:|---:|---:|---:",
    ]
    for (mode, horizon, opened), group in sorted(grouped.items()):
        n = len(group)
        avg_end = sum(x.end_bps for x in group) / n
        avg_mfe = sum(x.mfe_bps for x in group) / n
        avg_mae = sum(x.mae_bps for x in group) / n
        above_cost = sum(x.mfe_bps > x.cost_bps for x in group) / n * 100
        above_target = sum(x.mfe_bps >= x.target_reference_bps for x in group) / n * 100
        lines.append(
            f"{mode} | {horizon}s | {'yes' if opened else 'no'} | {n} | {avg_end:.2f} | {avg_mfe:.2f} | "
            f"{avg_mae:.2f} | {above_cost:.1f}% | {above_target:.1f}%"
        )

    lines += ["", "All modes by horizon:"]
    for horizon in horizons:
        group = [x for x in samples if x.horizon_s == horizon]
        if not group:
            continue
        opened_group = [x for x in group if x.opened]
        blocked_group = [x for x in group if not x.opened]
        for label, subset in (("opened", opened_group), ("blocked", blocked_group)):
            if not subset:
                continue
            n = len(subset)
            avg_end = sum(x.end_bps for x in subset) / n
            avg_mfe = sum(x.mfe_bps for x in subset) / n
            avg_mae = sum(x.mae_bps for x in subset) / n
            above_cost = sum(x.mfe_bps > x.cost_bps for x in subset) / n * 100
            above_target = sum(x.mfe_bps >= x.target_reference_bps for x in subset) / n * 100
            lines.append(
                f"  {horizon}s {label}: n={n}, end={avg_end:.2f}bps, MFE={avg_mfe:.2f}, MAE={avg_mae:.2f}, "
                f"MFE>cost={above_cost:.1f}%, MFE>=ref_target={above_target:.1f}%"
            )

    lines += [
        "",
        "Interpretation: MFE says whether the market ever moved far enough in the candidate direction during the horizon; endpoint says where it ended. Neither alone proves an executable edge.",
        "Compare multiple unseen sessions. Do not tune thresholds on the same observations used to report performance.",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze forward path after v21.0.0 candidate signals")
    parser.add_argument("database", nargs="?", default="data/topai_v21_core3_paper.sqlite3")
    parser.add_argument("--session-id", type=int, default=None)
    parser.add_argument("--fee-rate", type=float, default=0.00055)
    parser.add_argument("--slippage-bps", type=float, default=1.5)
    args = parser.parse_args()
    print(run_study(args.database, args.session_id, args.fee_rate, args.slippage_bps))


if __name__ == "__main__":
    main()
