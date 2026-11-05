from __future__ import annotations

import json
import sqlite3
import fcntl
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from topai_scalper.domain.market import OrderBook, TradePrint
from topai_scalper.domain.trading import ClosedTrade, Decision, Position

D = Decimal


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class SQLiteStore:
    """Infrastructure repository: sessions, decisions, features, positions and trades."""

    def __init__(self, path: str, max_raw_trades: int):
        file = Path(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        self.path = str(file)
        self.max_raw_trades = max_raw_trades
        # Prevent two independent PAPER processes from writing separate balances
        # into one session database. POSIX flock is available on the Ubuntu target.
        self._lock_handle = open(self.path + ".lock", "a+", encoding="utf-8")
        try:
            fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._lock_handle.close()
            raise RuntimeError(
                f"Another TopAI Scalper process already owns database {self.path}. "
                "Stop that process or choose another DATABASE_PATH."
            ) from exc
        try:
            self.conn = sqlite3.connect(self.path, timeout=15)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA busy_timeout=15000")
            self.conn.execute("PRAGMA journal_size_limit=67108864")
            self.conn.execute("PRAGMA wal_autocheckpoint=2000")
            self.conn.execute("PRAGMA temp_store=MEMORY")
            self._create_schema()
            abandoned = self.conn.execute(
                "SELECT id FROM sessions WHERE status='running' ORDER BY id"
            ).fetchall()
            ids = [int(row["id"]) for row in abandoned]
            if ids:
                stamp = utc_now()
                self.conn.executemany(
                    "UPDATE sessions SET status='interrupted',ended_at=?,notes=? "
                    "WHERE id=? AND status='running'",
                    [(stamp, "Process ended without a graceful shutdown; recovered on next start.", sid)
                     for sid in ids],
                )
            cur = self.conn.execute(
                "INSERT INTO sessions(started_at,initial_balance,status,version) VALUES(?,?,?,?)",
                (utc_now(), "0", "running", "v21.0.0"),
            )
            self.session_id = int(cur.lastrowid)
            stale = self.conn.execute(
                "SELECT symbol,session_id,side,qty,entry_price,opened_at FROM paper_positions"
            ).fetchall()
            if stale:
                self.conn.execute(
                    "INSERT INTO bot_events(session_id,ts,level,event,details) VALUES(?,?,?,?,?)",
                    (self.session_id, utc_now(), "WARNING", "ORPHANED_PAPER_POSITIONS",
                     json.dumps([dict(row) for row in stale], separators=(",", ":"))),
                )
                self.conn.execute("DELETE FROM paper_positions")
            if ids:
                self.conn.execute(
                    "INSERT INTO bot_events(session_id,ts,level,event,details) VALUES(?,?,?,?,?)",
                    (self.session_id, utc_now(), "WARNING", "INTERRUPTED_SESSIONS_RECOVERED",
                     json.dumps(ids, separators=(",", ":"))),
                )
            self.conn.commit()
            self._raw_buffer: list[tuple] = []
        except Exception:
            try:
                if hasattr(self, "conn"):
                    self.conn.close()
            finally:
                fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)
                self._lock_handle.close()
            raise

    def _create_schema(self) -> None:
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS sessions(
          id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT,
          initial_balance TEXT NOT NULL, ending_balance TEXT, ending_equity TEXT,
          status TEXT NOT NULL, version TEXT NOT NULL, notes TEXT
        );
        CREATE TABLE IF NOT EXISTS market_observations(
          id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, ts TEXT NOT NULL,
          symbol TEXT NOT NULL, mid TEXT NOT NULL, features_json TEXT NOT NULL,
          regime TEXT NOT NULL, score REAL NOT NULL, decision TEXT NOT NULL,
          accepted INTEGER NOT NULL DEFAULT 0, candidate_side TEXT, candidate_mode TEXT,
          entry_timing TEXT, pullback_depth_bps REAL,
          FOREIGN KEY(session_id) REFERENCES sessions(id)
        );
        CREATE INDEX IF NOT EXISTS idx_obs_session_symbol_ts ON market_observations(session_id,symbol,ts);
        CREATE TABLE IF NOT EXISTS trade_decisions(
          id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, ts TEXT NOT NULL,
          symbol TEXT NOT NULL, regime TEXT NOT NULL, score REAL NOT NULL,
          accepted INTEGER NOT NULL, reason TEXT NOT NULL, side TEXT, mode TEXT,
          opportunity_bps REAL, target_bps REAL, stop_bps REAL, cost_bps REAL,
          holding_horizon_s INTEGER NOT NULL DEFAULT 180, features_json TEXT NOT NULL,
          entry_timing TEXT, pullback_depth_bps REAL,
          FOREIGN KEY(session_id) REFERENCES sessions(id)
        );
        CREATE INDEX IF NOT EXISTS idx_decisions_session_ts ON trade_decisions(session_id,ts);
        CREATE TABLE IF NOT EXISTS paper_positions(
          symbol TEXT PRIMARY KEY, session_id INTEGER NOT NULL, side TEXT NOT NULL,
          qty TEXT NOT NULL, entry_price TEXT NOT NULL, opened_at TEXT NOT NULL,
          mode TEXT NOT NULL, features_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS trades(
          id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, symbol TEXT NOT NULL,
          side TEXT NOT NULL, qty TEXT NOT NULL, entry_price TEXT NOT NULL, exit_price TEXT NOT NULL,
          gross_pnl TEXT NOT NULL, fees TEXT NOT NULL, net_pnl TEXT NOT NULL,
          opened_at TEXT NOT NULL, closed_at TEXT NOT NULL, duration_s REAL NOT NULL,
          exit_reason TEXT NOT NULL, mode TEXT NOT NULL, regime TEXT NOT NULL,
          signal_score REAL NOT NULL, target_bps REAL NOT NULL, stop_bps REAL NOT NULL,
          round_trip_cost_bps REAL NOT NULL, mfe_bps REAL NOT NULL, mae_bps REAL NOT NULL,
          mfe_60s_bps REAL, mfe_120s_bps REAL, mfe_180s_bps REAL, mfe_300s_bps REAL,
          holding_horizon_s INTEGER NOT NULL DEFAULT 180, entry_features_json TEXT NOT NULL,
          entry_timing TEXT NOT NULL DEFAULT 'early_impulse', pullback_depth_bps REAL NOT NULL DEFAULT 0,
          FOREIGN KEY(session_id) REFERENCES sessions(id)
        );
        CREATE INDEX IF NOT EXISTS idx_trades_session_closed ON trades(session_id,closed_at);
        CREATE INDEX IF NOT EXISTS idx_trades_symbol_closed ON trades(symbol,closed_at);
        CREATE TABLE IF NOT EXISTS equity_points(
          id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, ts TEXT NOT NULL,
          balance TEXT NOT NULL, equity TEXT NOT NULL, open_positions INTEGER NOT NULL,
          FOREIGN KEY(session_id) REFERENCES sessions(id)
        );
        CREATE TABLE IF NOT EXISTS bot_events(
          id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, ts TEXT NOT NULL,
          level TEXT NOT NULL, event TEXT NOT NULL, details TEXT,
          FOREIGN KEY(session_id) REFERENCES sessions(id)
        );
        CREATE TABLE IF NOT EXISTS raw_public_trades(
          id INTEGER PRIMARY KEY, ts TEXT NOT NULL, exchange_ts_ms INTEGER NOT NULL,
          symbol TEXT NOT NULL, side TEXT NOT NULL, price TEXT NOT NULL, qty TEXT NOT NULL,
          trade_id TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_raw_symbol_ts ON raw_public_trades(symbol,exchange_ts_ms);
        CREATE TABLE IF NOT EXISTS post_only_probes(
          id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, created_at TEXT NOT NULL,
          symbol TEXT NOT NULL, side TEXT NOT NULL, quote_price TEXT NOT NULL, qty TEXT NOT NULL,
          queue_ahead_initial TEXT NOT NULL, queue_ahead_remaining TEXT NOT NULL,
          filled_qty TEXT NOT NULL DEFAULT '0', status TEXT NOT NULL,
          maker_fee_rate REAL NOT NULL, ttl_s REAL NOT NULL, filled_at TEXT,
          markout_5s_net_bps REAL, markout_15s_net_bps REAL,
          markout_30s_net_bps REAL, markout_60s_net_bps REAL,
          FOREIGN KEY(session_id) REFERENCES sessions(id)
        );
        CREATE INDEX IF NOT EXISTS idx_post_only_session_symbol ON post_only_probes(session_id,symbol,created_at);
        """)
        # Safe additive migrations for databases created by earlier v16 builds.
        self._ensure_column("trade_decisions", "holding_horizon_s", "INTEGER NOT NULL DEFAULT 180")
        self._ensure_column("trades", "holding_horizon_s", "INTEGER NOT NULL DEFAULT 180")
        self._ensure_column("trades", "mfe_300s_bps", "REAL")
        self._ensure_column("market_observations", "entry_timing", "TEXT")
        self._ensure_column("market_observations", "pullback_depth_bps", "REAL")
        self._ensure_column("trade_decisions", "entry_timing", "TEXT")
        self._ensure_column("trade_decisions", "pullback_depth_bps", "REAL")
        self._ensure_column("trades", "entry_timing", "TEXT NOT NULL DEFAULT 'early_impulse'")
        self._ensure_column("trades", "pullback_depth_bps", "REAL NOT NULL DEFAULT 0")
        self.conn.commit()

    def _ensure_column(self, table: str, column: str, declaration: str) -> None:
        columns = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    def create_post_only_probe(self, created_at: str, symbol: str, side: str,
                               quote_price: Decimal, qty: Decimal, queue_ahead: Decimal,
                               maker_fee_rate: float, ttl_s: float) -> int:
        with self.conn:
            cur = self.conn.execute("""INSERT INTO post_only_probes
              (session_id,created_at,symbol,side,quote_price,qty,queue_ahead_initial,
               queue_ahead_remaining,filled_qty,status,maker_fee_rate,ttl_s)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
              (self.session_id, created_at, symbol, side, str(quote_price), str(qty),
               str(queue_ahead), str(queue_ahead), "0", "pending", maker_fee_rate, ttl_s))
            return int(cur.lastrowid)

    def update_post_only_probe(self, probe_id: int, *, status: str | None = None,
                               filled_qty: Decimal | None = None,
                               queue_ahead_remaining: Decimal | None = None,
                               filled_at: str | None = None,
                               markout_horizon_s: int | None = None,
                               markout_net_bps: float | None = None) -> None:
        updates: list[str] = []
        values: list[Any] = []
        if status is not None:
            updates.append("status=?")
            values.append(status)
        if filled_qty is not None:
            updates.append("filled_qty=?")
            values.append(str(filled_qty))
        if queue_ahead_remaining is not None:
            updates.append("queue_ahead_remaining=?")
            values.append(str(queue_ahead_remaining))
        if filled_at is not None:
            updates.append("filled_at=COALESCE(filled_at,?)")
            values.append(filled_at)
        if markout_horizon_s in {5, 15, 30, 60} and markout_net_bps is not None:
            updates.append(f"markout_{markout_horizon_s}s_net_bps=?")
            values.append(float(markout_net_bps))
        if not updates:
            return
        values.append(probe_id)
        with self.conn:
            self.conn.execute(f"UPDATE post_only_probes SET {', '.join(updates)} WHERE id=?", values)

    def set_initial_balance(self, balance: Decimal) -> None:
        with self.conn:
            self.conn.execute("UPDATE sessions SET initial_balance=? WHERE id=?", (str(balance), self.session_id))

    def event(self, level: str, event: str, details: str = "") -> None:
        with self.conn:
            self.conn.execute("INSERT INTO bot_events(session_id,ts,level,event,details) VALUES(?,?,?,?,?)",
                              (self.session_id, utc_now(), level, event, details))

    def save_observation(self, book: OrderBook, features: dict[str, Any], decision: Decision) -> None:
        # Full feature JSON is stored once in market_observations. trade_decisions
        # retains the compact decision ledger; duplicating a 1KB+ JSON payload in
        # both tables doubled the database growth during long PAPER sessions.
        timestamp = utc_now()
        features_json = json.dumps(features, separators=(",", ":"))
        with self.conn:
            signal = decision.signal
            accepted = int(decision.reason == "signal_opened")
            self.conn.execute("""INSERT INTO market_observations
              (session_id,ts,symbol,mid,features_json,regime,score,decision,accepted,candidate_side,candidate_mode,entry_timing,pullback_depth_bps)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (self.session_id, timestamp, book.symbol, str(book.mid), features_json,
               decision.regime, decision.score, decision.reason, accepted,
               signal.side if signal else None, signal.mode if signal else None,
               signal.entry_timing if signal else None, signal.pullback_depth_bps if signal else None))
            self.conn.execute("""INSERT INTO trade_decisions
              (session_id,ts,symbol,regime,score,accepted,reason,side,mode,opportunity_bps,target_bps,stop_bps,cost_bps,holding_horizon_s,features_json,entry_timing,pullback_depth_bps)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (self.session_id, timestamp, book.symbol, decision.regime, decision.score,
               accepted, decision.reason, signal.side if signal else None, signal.mode if signal else None,
               signal.opportunity_bps if signal else None, signal.target_bps if signal else None,
               signal.stop_bps if signal else None, signal.round_trip_cost_bps if signal else None,
               signal.holding_horizon_s if signal else 180, "{}",
               signal.entry_timing if signal else None, signal.pullback_depth_bps if signal else None))

    def save_raw_trade(self, trade: TradePrint) -> None:
        self._raw_buffer.append((
            datetime.fromtimestamp(trade.timestamp_ms / 1000, timezone.utc).isoformat(),
            trade.timestamp_ms, trade.symbol, trade.side, str(trade.price), str(trade.qty), trade.trade_id,
        ))
        if len(self._raw_buffer) >= 1000:
            self.flush_raw_trades()

    def flush_raw_trades(self) -> None:
        if not self._raw_buffer:
            return
        rows, self._raw_buffer = self._raw_buffer, []
        try:
            with self.conn:
                self.conn.executemany(
                    "INSERT INTO raw_public_trades(ts,exchange_ts_ms,symbol,side,price,qty,trade_id) VALUES(?,?,?,?,?,?,?)",
                    rows,
                )
                count = int(self.conn.execute("SELECT COUNT(*) FROM raw_public_trades").fetchone()[0])
                excess = count - self.max_raw_trades
                if excess > 0:
                    self.conn.execute(
                        "DELETE FROM raw_public_trades WHERE id IN (SELECT id FROM raw_public_trades ORDER BY id LIMIT ?)",
                        (excess,),
                    )
        except Exception:
            self._raw_buffer = rows + self._raw_buffer
            raise

    def save_open_position(self, position: Position) -> None:
        with self.conn:
            self.conn.execute("""INSERT OR REPLACE INTO paper_positions
              (symbol,session_id,side,qty,entry_price,opened_at,mode,features_json) VALUES(?,?,?,?,?,?,?,?)""",
              (position.symbol, self.session_id, position.side, str(position.qty), str(position.entry_price),
               position.opened_utc, position.mode, json.dumps(position.entry_features, separators=(",", ":"))))

    def save_closed_trade(self, trade: ClosedTrade, balance: Decimal) -> None:
        with self.conn:
            self.conn.execute("""INSERT INTO trades
              (session_id,symbol,side,qty,entry_price,exit_price,gross_pnl,fees,net_pnl,opened_at,closed_at,duration_s,
               exit_reason,mode,regime,signal_score,target_bps,stop_bps,round_trip_cost_bps,mfe_bps,mae_bps,
               mfe_60s_bps,mfe_120s_bps,mfe_180s_bps,mfe_300s_bps,holding_horizon_s,entry_features_json,entry_timing,pullback_depth_bps)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (self.session_id, trade.symbol, trade.side, str(trade.qty), str(trade.entry_price), str(trade.exit_price),
               str(trade.gross_pnl), str(trade.fees), str(trade.net_pnl), trade.opened_utc, trade.closed_utc,
               trade.duration_s, trade.reason, trade.mode, trade.regime, trade.signal_score, trade.target_bps,
               trade.stop_bps, trade.round_trip_cost_bps, trade.mfe_bps, trade.mae_bps,
               trade.mfe_60s_bps, trade.mfe_120s_bps, trade.mfe_180s_bps, trade.mfe_300s_bps,
               trade.holding_horizon_s, json.dumps(trade.entry_features, separators=(",", ":")),
               trade.entry_timing, trade.pullback_depth_bps))
            self.conn.execute("DELETE FROM paper_positions WHERE symbol=?", (trade.symbol,))
            self.conn.execute("INSERT INTO bot_events(session_id,ts,level,event,details) VALUES(?,?,?,?,?)",
                              (self.session_id, utc_now(), "INFO", "PAPER_CLOSE",
                               f"symbol={trade.symbol};reason={trade.reason};net={trade.net_pnl};balance={balance}"))

    def save_equity(self, balance: Decimal, equity: Decimal, open_positions: int) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO equity_points(session_id,ts,balance,equity,open_positions) VALUES(?,?,?,?,?)",
                              (self.session_id, utc_now(), str(balance), str(equity), open_positions))

    def finish(self, balance: Decimal, equity: Decimal, notes: str = "") -> None:
        with self.conn:
            self.conn.execute("UPDATE sessions SET ended_at=?,ending_balance=?,ending_equity=?,status='stopped',notes=? WHERE id=?",
                              (utc_now(), str(balance), str(equity), notes, self.session_id))

    def close(self) -> None:
        # The process lock must be released even if the last buffered write or
        # WAL checkpoint fails. A failed flush is still surfaced to the caller.
        try:
            self.flush_raw_trades()
            self.conn.commit()
            # Fold the WAL into the main database on a graceful stop. Live DBs
            # should still be backed up via SQLite backup API, never copied raw.
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            try:
                self.conn.close()
            finally:
                try:
                    fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)
                finally:
                    self._lock_handle.close()
