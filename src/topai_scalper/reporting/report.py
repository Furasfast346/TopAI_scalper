from __future__ import annotations

import argparse
import csv
from contextlib import closing
import sqlite3
from pathlib import Path


def create_report(db_path: str, out_dir: str | None = None) -> str:
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("BEGIN")
        conn.row_factory = sqlite3.Row
        session = conn.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT 1").fetchone()
        if session is None:
            return "Database has no sessions."
        sid = session["id"]
        trades = conn.execute("SELECT * FROM trades WHERE session_id=? ORDER BY closed_at", (sid,)).fetchall()
        decisions = conn.execute("SELECT * FROM trade_decisions WHERE session_id=?", (sid,)).fetchall()
        observations = conn.execute("SELECT COUNT(*) FROM market_observations WHERE session_id=?", (sid,)).fetchone()[0]
        events = conn.execute(
            "SELECT event,details FROM bot_events WHERE session_id=? AND event IN ('SESSION_START','UNIVERSE_SELECTION') ORDER BY id",
            (sid,),
        ).fetchall()
        try:
            post_only_rows = conn.execute(
                "SELECT status,COUNT(*) AS n,AVG(markout_5s_net_bps) AS m5,"
                "AVG(markout_15s_net_bps) AS m15,AVG(markout_30s_net_bps) AS m30,"
                "AVG(markout_60s_net_bps) AS m60 FROM post_only_probes WHERE session_id=? GROUP BY status",
                (sid,),
            ).fetchall()
        except sqlite3.OperationalError:
            post_only_rows = []

    gross = sum(float(t["gross_pnl"]) for t in trades)
    fees = sum(float(t["fees"]) for t in trades)
    net = sum(float(t["net_pnl"]) for t in trades)
    wins = sum(1 for t in trades if float(t["net_pnl"]) > 0)
    losses = len(trades) - wins
    pf_gain = sum(float(t["net_pnl"]) for t in trades if float(t["net_pnl"]) > 0)
    pf_loss = abs(sum(float(t["net_pnl"]) for t in trades if float(t["net_pnl"]) < 0))
    profit_factor = pf_gain / pf_loss if pf_loss else float("inf")
    drawdown = 0.0
    equity = high_water = float(session["initial_balance"] or 0)
    for trade in trades:
        equity += float(trade["net_pnl"])
        high_water = max(high_water, equity)
        drawdown = max(drawdown, (high_water - equity) / high_water if high_water else 0)

    lines = [
        f"TopAI Scalper v21.0.0 report — session {sid}",
        f"Started: {session['started_at']}",
        f"Session status: {session['status']} | ended: {session['ended_at'] or 'not recorded'}",
        f"Trades: {len(trades)} | wins: {wins} | losses: {losses} | win rate: {wins / len(trades) * 100:.1f}%" if trades else "Trades: 0",
        f"Gross PnL: {gross:.4f} USDT | fees: {fees:.4f} USDT | net: {net:.4f} USDT",
        f"Profit factor (net): {profit_factor:.3f} | max closed-trade drawdown: {drawdown * 100:.3f}%",
        f"Observations: {observations} | signal decisions: {len(decisions)}",
        "", "Universe / session events:",
        *[f"  {row['event']}: {(row['details'] or '')[:1800]}" for row in events],
        "", "By mode:",
    ]
    by_mode: dict[str, list[sqlite3.Row]] = {}
    for trade in trades:
        by_mode.setdefault(trade["mode"], []).append(trade)
    for mode, rows in sorted(by_mode.items()):
        lines.append(f"  {mode}: n={len(rows)} net={sum(float(x['net_pnl']) for x in rows):.4f} fees={sum(float(x['fees']) for x in rows):.4f}")
    lines += ["", "By adaptive holding horizon:"]
    by_horizon: dict[int, list[sqlite3.Row]] = {}
    for trade in trades:
        by_horizon.setdefault(int(trade["holding_horizon_s"] or 180), []).append(trade)
    for horizon, rows in sorted(by_horizon.items()):
        lines.append(f"  {horizon}s: n={len(rows)} net={sum(float(x['net_pnl']) for x in rows):.4f}")
    lines += ["", "By entry timing:"]
    by_timing: dict[str, list[sqlite3.Row]] = {}
    for trade in trades:
        by_timing.setdefault(trade["entry_timing"] or "unknown", []).append(trade)
    for timing, rows in sorted(by_timing.items()):
        lines.append(f"  {timing}: n={len(rows)} net={sum(float(x['net_pnl']) for x in rows):.4f}")
    lines += ["", "By exit reason:"]
    by_reason: dict[str, list[sqlite3.Row]] = {}
    for trade in trades:
        by_reason.setdefault(trade["exit_reason"], []).append(trade)
    for reason, rows in sorted(by_reason.items()):
        lines.append(f"  {reason}: n={len(rows)} net={sum(float(x['net_pnl']) for x in rows):.4f}")
    lines += ["", "Top decision blocks:"]
    block_rows = {}
    for row in decisions:
        if not row["accepted"]:
            block_rows[row["reason"]] = block_rows.get(row["reason"], 0) + 1
    for reason, count in sorted(block_rows.items(), key=lambda item: item[1], reverse=True)[:12]:
        lines.append(f"  {reason}: {count}")

    lines += ["", "Post-Only shadow research (counterfactual):"]
    if post_only_rows:
        for row in post_only_rows:
            lines.append(
                f"  {row['status']}: n={row['n']} m5={row['m5'] if row['m5'] is not None else 'na'} "
                f"m15={row['m15'] if row['m15'] is not None else 'na'} "
                f"m30={row['m30'] if row['m30'] is not None else 'na'} "
                f"m60={row['m60'] if row['m60'] is not None else 'na'}"
            )
    else:
        lines.append("  No Post-Only shadow probes recorded.")

    report = "\n".join(lines)
    if out_dir:
        output = Path(out_dir)
        output.mkdir(parents=True, exist_ok=True)
        (output / f"session_{sid}_report.txt").write_text(report, encoding="utf-8")
        if trades:
            with (output / f"session_{sid}_trades.csv").open("w", newline="", encoding="utf-8") as file:
                writer = csv.writer(file)
                writer.writerow(trades[0].keys())
                writer.writerows([tuple(row) for row in trades])
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze a TopAI Scalper v21.0.0 SQLite paper-trading database")
    parser.add_argument("database", nargs="?", default="data/topai_v21_core3_paper.sqlite3")
    parser.add_argument("--export", default="", help="Optional export directory")
    args = parser.parse_args()
    print(create_report(args.database, args.export or None))


if __name__ == "__main__":
    main()
