from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from time import monotonic
from typing import Callable

from topai_scalper.application.features import FeatureEngine
from topai_scalper.application.position_manager import PositionManager
from topai_scalper.application.risk import RiskManager
from topai_scalper.application.strategy import StrategyEngine
from topai_scalper.config import Settings
from topai_scalper.domain.market import OrderBook, TradePrint
from topai_scalper.domain.trading import Decision
from topai_scalper.infrastructure.paper_broker import PaperBroker
from topai_scalper.infrastructure.sqlite_store import SQLiteStore
from topai_scalper.infrastructure.post_only_research import PostOnlyResearch

D = Decimal


class PaperTradingService:
    """Application layer: coordinates features, signals, risk, paper execution and persistence."""

    def __init__(self, settings: Settings, features: FeatureEngine, strategy: StrategyEngine,
                 risk: RiskManager, position_manager: PositionManager, broker: PaperBroker,
                 store: SQLiteStore, notify: Callable[[str], None],
                 post_only_research: PostOnlyResearch | None = None):
        self.settings = settings
        self.features = features
        self.strategy = strategy
        self.risk = risk
        self.position_manager = position_manager
        self.broker = broker
        self.store = store
        self.notify = notify
        self.post_only_research = post_only_research
        self.books: dict[str, OrderBook] = {}
        self.last_observation_at: dict[str, float] = {}
        self.last_feature_eval_at: dict[str, float] = {}
        self.opened = 0
        self.closed = 0
        self.blocks: dict[str, Counter[str]] = defaultdict(Counter)
        self.regime_counts: dict[str, Counter[str]] = defaultdict(Counter)
        self.entry_modes: dict[str, Counter[str]] = defaultdict(Counter)
        self._utc_day = datetime.now(timezone.utc).date()
        # Daily drawdown is measured from marked-to-market equity, not only closed PnL.
        self._day_start_equity = broker.balance
        self._last_equity_save = 0.0

    def on_trade(self, trade: TradePrint) -> None:
        self.features.on_trade(trade)
        if self.post_only_research is not None:
            self.post_only_research.on_trade(trade)
        if self.settings.store_raw_trades:
            self.store.save_raw_trade(trade)

    def on_book(self, book: OrderBook, now: float | None = None) -> list[str]:
        current = monotonic() if now is None else now
        self.books[book.symbol] = book
        if self.post_only_research is not None:
            self.post_only_research.on_book(book, current)
        last_eval = self.last_feature_eval_at.get(book.symbol, 0.0)
        if current - last_eval < self.settings.feature_eval_interval_s:
            return []
        self.last_feature_eval_at[book.symbol] = current
        features = self.features.on_book(book)
        if features is None:
            return []
        self._maybe_reset_daily_guard()
        messages: list[str] = []
        position = self.broker.positions.get(book.symbol)

        if position is not None:
            exit_reason = self.position_manager.evaluate(position, book, features, current)
            if exit_reason:
                closed = self.broker.close_position(book, current, exit_reason)
                if closed:
                    self.risk.register_close(closed.net_pnl, current, closed.symbol, closed.side, closed.reason)
                    self.store.save_closed_trade(closed, self.broker.balance)
                    self.closed += 1
                    msg = (
                        f"PAPER_CLOSE {closed.symbol} side={closed.side} reason={closed.reason} "
                        f"gross={closed.gross_pnl:.4f} fees={closed.fees:.4f} net={closed.net_pnl:.4f} "
                        f"balance={self.broker.balance:.4f} held_s={closed.duration_s:.1f} "
                        f"mfe_bps={closed.mfe_bps:.1f} mae_bps={closed.mae_bps:.1f} "
                        f"strategy=v21.0.0 mode={closed.mode} regime={closed.regime} "
                        f"score={closed.signal_score:.3f} target_bps={closed.target_bps:.1f} "
                        f"stop_bps={closed.stop_bps:.1f} cost_bps={closed.round_trip_cost_bps:.1f} "
                        f"mfe_60s_bps={closed.mfe_60s_bps if closed.mfe_60s_bps is not None else 'na'} "
                        f"mfe_120s_bps={closed.mfe_120s_bps if closed.mfe_120s_bps is not None else 'na'} "
                        f"mfe_180s_bps={closed.mfe_180s_bps if closed.mfe_180s_bps is not None else 'na'} "
                        f"mfe_300s_bps={closed.mfe_300s_bps if closed.mfe_300s_bps is not None else 'na'} "
                        f"horizon_s={closed.holding_horizon_s}"
                    )
                    messages.append(msg)
                    self.notify("📊 " + msg)

        # No overlapping position for the same symbol; after a close, cooldown prevents churn.
        decision = self.strategy.evaluate(features)
        self.regime_counts[book.symbol][decision.regime] += 1
        if book.symbol in self.broker.positions:
            decision = Decision(book.symbol, decision.regime, decision.score, "position_open")
        elif decision.signal is not None:
            daily_pnl, stale_positions = self._daily_mark_to_market_pnl(current)
            if stale_positions:
                decision = Decision(book.symbol, decision.regime, decision.score,
                                    "stale_open_position_mark", decision.signal)
                accepted, reason = False, "stale_open_position_mark"
            else:
                accepted, reason = self.risk.validate(
                    decision.signal, book, current, daily_pnl,
                    self.broker.balance, self.broker.positions, self.broker.initial_balance,
                )
            if not accepted:
                decision = Decision(book.symbol, decision.regime, decision.score, reason, decision.signal,
                                    research_only=decision.research_only)
            else:
                candidate = decision.signal
                qty = self.risk.size_order(candidate, book, self.broker.balance,
                                           self.broker.initial_balance, self.broker.positions)
                if qty <= 0:
                    decision = Decision(book.symbol, decision.regime, decision.score, "size_below_minimum",
                                        candidate, research_only=decision.research_only)
                else:
                    # Maker Shadow receives directional candidates even if taker
                    # economics reject them. It never submits an exchange order.
                    if self.post_only_research is not None:
                        self.post_only_research.submit(book, candidate, qty, current)

                    if decision.research_only:
                        # Explicitly research-only: do not pass to PaperBroker.
                        pass
                    else:
                        # Iterate size-aware L2 costs, then independently verify the
                        # final quantity. The previous two-pass loop could leave a
                        # final size that had not been priced against its own impact.
                        viable = True
                        for _ in range(6):
                            actual_cost = self.broker.estimate_round_trip_cost_bps(book, candidate.side, qty)
                            if actual_cost is None:
                                viable = False
                                decision = Decision(book.symbol, decision.regime, decision.score,
                                                    "insufficient_visible_depth", candidate)
                                break
                            repriced = self.strategy.reprice_for_execution_cost(candidate, actual_cost)
                            if repriced is None:
                                viable = False
                                decision = Decision(book.symbol, decision.regime, decision.score,
                                                    "execution_cost_erases_edge", candidate)
                                break
                            next_qty = self.risk.size_order(repriced, book, self.broker.balance,
                                                            self.broker.initial_balance, self.broker.positions)
                            if next_qty <= 0:
                                viable = False
                                decision = Decision(book.symbol, decision.regime, decision.score,
                                                    "size_below_minimum_after_costs", repriced)
                                break
                            stable_qty = next_qty == qty
                            candidate, qty = repriced, next_qty
                            if stable_qty:
                                break
                        else:
                            viable = False
                            decision = Decision(book.symbol, decision.regime, decision.score,
                                                "execution_cost_did_not_converge", candidate)

                        if viable:
                            final_cost = self.broker.estimate_round_trip_cost_bps(book, candidate.side, qty)
                            final_signal = (self.strategy.reprice_for_execution_cost(candidate, final_cost)
                                            if final_cost is not None else None)
                            final_qty = (self.risk.size_order(final_signal, book, self.broker.balance,
                                                             self.broker.initial_balance, self.broker.positions)
                                         if final_signal is not None else D("0"))
                            if final_signal is None or final_qty <= 0 or final_qty != qty:
                                decision = Decision(book.symbol, decision.regime, decision.score,
                                                    "execution_cost_final_check_failed", candidate)
                            else:
                                candidate = final_signal
                                opened = self.broker.open_position(candidate, book, qty, current)
                                if opened:
                                    opened.entry_features = features.to_dict()
                                    self.store.save_open_position(opened)
                                    self.risk.register_open(book.symbol, current)
                                    self.entry_modes[book.symbol][opened.mode] += 1
                                    self.opened += 1
                                    msg = (
                                        f"PAPER_OPEN {opened.symbol} side={opened.side} qty={opened.qty} "
                                        f"price={opened.entry_price} notional={opened.qty * opened.entry_price:.2f} "
                                        f"estimated_stop_risk={opened.qty * opened.entry_price * Decimal(str(opened.stop_bps + opened.round_trip_cost_bps)) / Decimal('10000'):.2f} "
                                        f"strategy=v21.0.0 mode={opened.mode} regime={opened.regime} signal_strength={opened.signal_score:.3f} "
                                        f"move_budget_proxy_bps={candidate.opportunity_bps:.1f} "
                                        f"target_bps={opened.target_bps:.1f} stop_bps={opened.stop_bps:.1f} "
                                        f"cost_bps={opened.round_trip_cost_bps:.1f} "
                                        f"entry_extension={candidate.entry_extension:.2f} "
                                        f"risk_multiplier={candidate.risk_multiplier:.2f} horizon_s={candidate.holding_horizon_s} "
                                        f"entry_timing={candidate.entry_timing} pullback_bps={candidate.pullback_depth_bps:.1f}"
                                    )
                                    messages.append(msg)
                                    self.notify("📊 " + msg)
                                    decision = Decision(book.symbol, decision.regime, decision.score, "signal_opened", candidate)
                                else:
                                    decision = Decision(book.symbol, decision.regime, decision.score,
                                                        "paper_fill_rejected", candidate)

        self.blocks[book.symbol][decision.reason] += 1
        self._save_observation_if_due(
            book, features, decision, current,
            # Research-only candidates are sampled at the normal cadence; forcing
            # a write every 250ms caused oversized databases with no extra edge data.
            force=decision.reason == "signal_opened",
        )
        if current - self._last_equity_save >= 5.0:
            equity = self.broker.mark_to_market_equity(self.books)
            self.store.save_equity(self.broker.balance, equity, len(self.broker.positions))
            self._last_equity_save = current
        return messages

    def _save_observation_if_due(self, book: OrderBook, features, decision: Decision, now: float,
                                 force: bool = False) -> None:
        last = self.last_observation_at.get(book.symbol, 0.0)
        if force or now - last >= self.settings.snapshot_interval_s:
            self.store.save_observation(book, features.to_dict(), decision)
            self.last_observation_at[book.symbol] = now

    def _daily_mark_to_market_pnl(self, now: float) -> tuple[Decimal, list[str]]:
        """Return current-day equity change and any positions lacking a fresh mark."""
        stale_positions = [
            symbol for symbol in self.broker.positions
            if symbol not in self.books
            or not self.books[symbol].is_fresh(self.settings.max_book_age_s, now)
        ]
        if stale_positions:
            return D("0"), stale_positions
        equity = self.broker.mark_to_market_equity(self.books)
        return equity - self._day_start_equity, []

    def _maybe_reset_daily_guard(self) -> None:
        day = datetime.now(timezone.utc).date()
        if day != self._utc_day:
            # Do not reset the daily baseline while an open position has no fresh mark.
            stale_positions = [
                symbol for symbol in self.broker.positions
                if symbol not in self.books
                or not self.books[symbol].is_fresh(self.settings.max_book_age_s)
            ]
            if stale_positions:
                return
            self._day_start_equity = self.broker.mark_to_market_equity(self.books)
            self._utc_day = day
            self.broker.daily_realized_pnl = D("0")
            self.risk.daily_halt = False
            self.store.event("INFO", "UTC_DAILY_RESET", f"new_day={day.isoformat()};start_equity={self._day_start_equity}")

    def health_summary(self, interval_s: float) -> list[str]:
        lines = [
            f"HEALTH strategy=v21.0.0 symbols={len(self.settings.symbols)} report_interval={interval_s / 60:.1f}m "
            f"opened_session={self.opened} closed_session={self.closed} open_positions={len(self.broker.positions)} "
            f"balance={self.broker.balance:.2f} equity={self.broker.mark_to_market_equity(self.books):.2f} "
            f"session_pnl={self.broker.balance - self.broker.initial_balance:.2f} "
            f"daily_realized_pnl={self.broker.daily_realized_pnl:.2f} "
            f"daily_mtm_pnl={self._daily_mark_to_market_pnl(monotonic())[0]:.2f} "
            f"daily_halt={self.risk.daily_halt} circuit_breaker={monotonic() < self.risk.breaker_until}"
        ]
        if self.post_only_research is not None:
            lines.append(self.post_only_research.summary())
        for symbol in self.settings.symbols:
            book = self.books.get(symbol)
            feature = self.features.latest(symbol)
            if feature is None:
                detail = "no_features"
            else:
                detail = (
                    f"spread={feature.spread_bps:.2f}bps flow5={feature.flow_5s:.2f} "
                    f"prints5={feature.flow_prints_5s} prints15={feature.flow_prints_15s} "
                    f"trade_notional5={feature.trade_notional_5s:.0f} "
                    f"ret5={feature.return_5s_bps:.2f}bps ret15={feature.return_15s_bps:.2f}bps "
                    f"obi5={feature.book_imbalance_5:.2f} micro={feature.microprice_edge_bps:.2f}bps "
                    f"ER={feature.efficiency_20s:.2f} vol30={feature.realized_vol_30s_bps:.1f}bps "
                    f"history={'ready' if feature.history_ready else 'warming_up'}"
                )
            top_blocks = ",".join(f"{k}={v}" for k, v in self.blocks[symbol].most_common(5)) or "none"
            regime_counts = ",".join(f"{k}={v}" for k, v in self.regime_counts[symbol].most_common()) or "none"
            mode_counts = ",".join(f"{k}={v}" for k, v in self.entry_modes[symbol].items()) or "none"
            book_age = None if book is None or not book.received_at else max(0.0, monotonic() - book.received_at)
            age_text = "na" if book_age is None else f"{book_age:.1f}s"
            update_text = "na" if book is None or book.update_id is None else str(book.update_id)
            lines.append(
                f"  {symbol}: book={'fresh' if book and book.is_fresh(self.settings.max_book_age_s) else 'stale'} "
                f"book_age={age_text} update_id={update_text} "
                f"regimes=[{regime_counts}] opened_modes=[{mode_counts}] "
                f"top_blocks=[{top_blocks}] {detail}"
            )
        return lines

    def health_issues(self) -> list[str]:
        issues: list[str] = []
        for symbol in self.settings.symbols:
            book = self.books.get(symbol)
            if book is None or not book.is_fresh(self.settings.max_book_age_s):
                age = None if book is None or not book.received_at else max(0.0, monotonic() - book.received_at)
                age_text = "never" if age is None else f"{age:.1f}s"
                update_text = "na" if book is None or book.update_id is None else str(book.update_id)
                issues.append(f"{symbol}: order book missing/stale age={age_text} update_id={update_text}")
        return issues

    def shutdown_close_positions(self) -> list[str]:
        messages: list[str] = []
        now = monotonic()
        for symbol in list(self.broker.positions):
            book = self.books.get(symbol)
            if book and book.is_fresh(self.settings.max_book_age_s, now):
                trade = self.broker.close_position(book, now, "SESSION_END")
                if trade:
                    self.risk.register_close(trade.net_pnl, now, trade.symbol, trade.side, trade.reason)
                    self.store.save_closed_trade(trade, self.broker.balance)
                    self.closed += 1
                    messages.append(f"PAPER_CLOSE {symbol} reason=SESSION_END net={trade.net_pnl:.4f}")
            else:
                self.store.event("WARNING", "POSITION_NOT_CLOSED", f"symbol={symbol};reason=no_fresh_book")
        return messages
