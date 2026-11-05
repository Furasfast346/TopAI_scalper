from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal as D
from dataclasses import replace
from pathlib import Path
from time import monotonic
from unittest.mock import patch

from topai_scalper import __version__
from topai_scalper.application.features import FeatureEngine
from topai_scalper.application.risk import RiskManager
from topai_scalper.application.strategy import StrategyEngine
from topai_scalper.application.position_manager import PositionManager
from topai_scalper.application.service import PaperTradingService
from topai_scalper.config import Settings, _float
from topai_scalper.domain.instruments import InstrumentRules
from topai_scalper.domain.market import OrderBook, TradePrint
from topai_scalper.domain.trading import MarketFeatures, Signal
from topai_scalper.infrastructure.paper_broker import PaperBroker
from topai_scalper.infrastructure.sqlite_store import SQLiteStore, utc_now
from topai_scalper.infrastructure.bybit_feed import BybitPublicFeed
from topai_scalper.infrastructure.post_only_research import PostOnlyResearch
from topai_scalper.infrastructure.universe import BybitUniverseDiscovery, FALLBACK_EXTRAS, parse_instrument_rules
from topai_scalper.reporting.backup import backup_database
from topai_scalper.research.edge_study import run_study


def make_book(symbol="BTCUSDT", bid="99.99", ask="100.01"):
    return OrderBook(
        symbol=symbol,
        bids={D(bid): D("10"), D(str(D(bid) - D("0.01"))): D("20"), D(str(D(bid) - D("0.02"))): D("25")},
        asks={D(ask): D("8"), D(str(D(ask) + D("0.01"))): D("16"), D(str(D(ask) + D("0.02"))): D("20")},
        update_id=1, sequence=1, exchange_ts_ms=1_000_000,
        received_at=monotonic(), valid=True,
    )


def bullish_features(symbol="BTCUSDT"):
    return MarketFeatures(
        symbol=symbol, timestamp_ms=1_000_000, mid=D("100"), spread_bps=0.2,
        flow_5s=0.70, flow_15s=0.50, flow_prints_5s=10,
        return_5s_bps=4.0, return_15s_bps=8.0, return_30s_bps=12.0,
        range_5s_bps=5.0, range_30s_bps=100.0, realized_vol_30s_bps=8.0,
        efficiency_20s=0.75, mean_zscore_30s=0.2,
        book_imbalance_5=0.40, book_imbalance_10=0.35,
        microprice_edge_bps=0.30, bid_depth_usd_5=100_000, ask_depth_usd_5=70_000,
    )


class ConfigTests(unittest.TestCase):
    def test_float_settings_reject_nan_and_infinity(self):
        for value in ("nan", "inf", "-inf"):
            with self.subTest(value=value), patch.dict("os.environ", {"TEST_SETTING": value}):
                with self.assertRaises(ValueError):
                    _float("TEST_SETTING", 1.0, 0.0, 2.0)

    def test_from_env_rejects_malformed_symbols_and_log_level(self):
        with patch.dict("os.environ", {"SYMBOLS": "BTCUSDT,../BAD", "LOG_LEVEL": "INFO"}, clear=True):
            with self.assertRaisesRegex(ValueError, "invalid Bybit symbol"):
                Settings.from_env()
        with patch.dict("os.environ", {"SYMBOLS": "BTCUSDT", "LOG_LEVEL": "LOUD"}, clear=True):
            with self.assertRaisesRegex(ValueError, "LOG_LEVEL"):
                Settings.from_env()


    def test_bybit_linear_instrument_rules_are_parsed(self):
        rules = parse_instrument_rules([{
            "symbol": "BTCUSDT",
            "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001",
                              "minNotionalValue": "5", "maxMktOrderQty": "500",
                              "maxOrderQty": "1190"},
            "priceFilter": {"tickSize": "0.1"},
        }], ("BTCUSDT", "ETHUSDT"))
        self.assertEqual(set(rules), {"BTCUSDT"})
        self.assertEqual(rules["BTCUSDT"].qty_step, D("0.001"))
        self.assertEqual(rules["BTCUSDT"].min_order_qty, D("0.001"))
        self.assertEqual(rules["BTCUSDT"].min_notional, D("5"))
        self.assertEqual(rules["BTCUSDT"].max_market_order_qty, D("500"))
        self.assertEqual(rules["BTCUSDT"].tick_size, D("0.1"))


class FeatureTests(unittest.TestCase):
    def test_features_are_causal_and_capture_flow_book_pressure(self):
        engine = FeatureEngine(("BTCUSDT",))
        base = 1_700_000_000_000
        local_base = 10_000.0
        for i in range(40):
            ts = base + i * 1000
            price = D("100") * (D("1") + D(i) * D("0.00002"))
            engine.on_trade(TradePrint("BTCUSDT", "Buy", price, D("2"), ts))
            book = OrderBook(
                "BTCUSDT", bids={price - D("0.01"): D("10"), price-D("0.02"):D("5")},
                asks={price + D("0.01"): D("3"), price+D("0.02"):D("2")},
                update_id=i+1, exchange_ts_ms=ts, received_at=local_base + i, valid=True,
            )
            features = engine.on_book(book)
        self.assertIsNotNone(features)
        self.assertGreater(features.flow_5s, 0.9)
        self.assertGreater(features.book_imbalance_5, 0)
        self.assertGreater(features.return_15s_bps, 0)
        self.assertGreater(features.ofi_updates_5s, 0)
        self.assertGreater(features.ofi_5s, 0)
        self.assertAlmostEqual(features.range_position_30s, 1.0, places=6)
        self.assertAlmostEqual(features.range_position_60s, 1.0, places=6)
        self.assertAlmostEqual(features.range_position_120s, 1.0, places=6)
        # Only 40s of history were supplied; 60s/120s-dependent decisions must wait.
        self.assertFalse(features.history_ready)
        self.assertEqual(StrategyEngine(Settings()).evaluate(features).reason, "warming_up")

    def test_flow_excludes_trades_newer_than_book_timestamp(self):
        from collections import deque
        queue = deque([
            TradePrint("BTCUSDT", "Buy", D("100"), D("1"), 10_000, "older"),
            TradePrint("BTCUSDT", "Sell", D("100"), D("10"), 12_000, "future"),
        ])
        flow, count = FeatureEngine._flow(queue, now_ms=11_000, window_ms=5_000)
        self.assertEqual(flow, 1.0)
        self.assertEqual(count, 1)

    def test_live_receive_clock_keeps_already_received_trade_despite_cts_skew(self):
        engine = FeatureEngine(("BTCUSDT",))
        # Exchange publicTrade.T is ahead of the matching-engine cts on the book,
        # but the trade message reached the process before this book update.
        engine.on_trade(TradePrint(
            "BTCUSDT", "Buy", D("100"), D("2"), 12_000, "received-first",
            received_monotonic_ms=10_100,
        ))
        book = OrderBook(
            "BTCUSDT", bids={D("99.99"): D("10")}, asks={D("100.01"): D("10")},
            exchange_ts_ms=10_000, received_at=10.2, valid=True,
        )
        features = engine.on_book(book)
        self.assertIsNotNone(features)
        self.assertEqual(features.flow_prints_5s, 1)
        self.assertEqual(features.flow_prints_15s, 1)
        self.assertEqual(features.trade_notional_5s, 200.0)

    def test_activity_gate_accepts_15s_fallback_when_5s_slice_is_quiet(self):
        from topai_scalper.application.strategy import RegimeDetector
        detector = RegimeDetector(Settings())
        f = replace(bullish_features(), flow_prints_5s=1, flow_prints_15s=6)
        self.assertTrue(detector.has_recent_trade_activity(f))
        f = replace(f, flow_prints_5s=0, flow_prints_15s=5)
        self.assertFalse(detector.has_recent_trade_activity(f))

    def test_duplicate_trade_ids_do_not_double_count_flow(self):
        engine = FeatureEngine(("BTCUSDT",))
        first = TradePrint("BTCUSDT", "Buy", D("100"), D("1"), 10_000, "same-id")
        duplicate = TradePrint("BTCUSDT", "Sell", D("100"), D("10"), 10_000, "same-id")
        engine.on_trade(first)
        engine.on_trade(duplicate)
        self.assertEqual(len(engine.trades["BTCUSDT"]), 1)
        flow, count = engine._flow(engine.trades["BTCUSDT"], 10_000, 5_000)
        self.assertEqual(flow, 1.0)
        self.assertEqual(count, 1)

    def test_out_of_order_book_is_ignored_and_long_gap_restarts_warmup(self):
        engine = FeatureEngine(("BTCUSDT",))
        base = 1_700_000_000_000
        local_base = 20_000.0
        latest = None
        for i in range(40):
            ts = base + i * 1000
            price = D("100") + D(i) / D("100")
            book = OrderBook("BTCUSDT", bids={price-D("0.01"): D("10")},
                             asks={price+D("0.01"): D("10")}, update_id=i+1,
                             exchange_ts_ms=ts, received_at=local_base + i, valid=True)
            latest = engine.on_book(book)
        stale = OrderBook("BTCUSDT", bids={D("100"): D("10")}, asks={D("100.02"): D("10")},
                          exchange_ts_ms=base + 10_000, received_at=local_base + 10.5, valid=True)
        self.assertIsNone(engine.on_book(stale))
        after_gap = OrderBook("BTCUSDT", bids={D("101"): D("10")}, asks={D("101.02"): D("10")},
                              exchange_ts_ms=base + 50_000, received_at=local_base + 50, valid=True)
        features = engine.on_book(after_gap)
        self.assertIsNotNone(features)
        self.assertFalse(features.history_ready)


    def test_history_uses_monotonic_receive_clock_not_stalled_exchange_cts(self):
        engine = FeatureEngine(("BTCUSDT",))
        exchange_base = 1_700_000_000_000
        local_base = 30_000.0
        features = None
        # Simulate a very active local book stream while matching-engine cts only
        # advances in two-second steps. Rolling price windows must still warm up.
        for i in range(601):
            # 249ms cadence deliberately avoids lining the 120s target up with
            # a sample timestamp; the pre-window anchor must survive pruning.
            local_seconds = i * 0.249
            exchange_ts = exchange_base + (i // 8) * 2_000
            price = D("100") + D(i) * D("0.0001")
            if i == 600:
                engine.on_trade(TradePrint("BTCUSDT", "Buy", price, D("1"), exchange_ts - 1000, "past"))
                engine.on_trade(TradePrint("BTCUSDT", "Sell", price, D("1"), exchange_ts + 1000, "future"))
            book = OrderBook(
                "BTCUSDT", bids={price - D("0.01"): D("10")},
                asks={price + D("0.01"): D("10")}, update_id=i + 1,
                exchange_ts_ms=exchange_ts, received_at=local_base + local_seconds, valid=True,
            )
            features = engine.on_book(book)
        self.assertIsNotNone(features)
        self.assertTrue(features.history_ready)
        self.assertEqual(features.timestamp_ms, exchange_ts)
        self.assertEqual(features.received_monotonic_ms, int((local_base + 149.4) * 1000))
        # Price-window timing uses local monotonic time, but trade causality still
        # uses exchange cts: the future print is not included in this book snapshot.
        self.assertEqual(features.flow_prints_5s, 1)
        self.assertEqual(features.flow_5s, 1.0)



class StrategyTests(unittest.TestCase):
    def test_trend_signal_requires_cost_hurdle_and_aligned_inputs(self):
        settings = Settings()
        decision = StrategyEngine(settings).evaluate(bullish_features())
        self.assertIsNotNone(decision.signal)
        self.assertEqual(decision.signal.side, "long")
        self.assertGreaterEqual(decision.signal.target_bps, decision.signal.round_trip_cost_bps * 1.20 - 1e-9)
        self.assertEqual(decision.signal.holding_horizon_s, 300)

    def test_flat_market_does_not_generate_signal(self):
        settings = Settings()
        f = MarketFeatures(
            symbol="BTCUSDT", timestamp_ms=1, mid=D("100"), spread_bps=0.1,
            flow_5s=0.01, flow_15s=0.00, flow_prints_5s=10,
            return_5s_bps=0.0, return_15s_bps=0.0, return_30s_bps=0.0,
            range_5s_bps=0.1, range_30s_bps=0.3, realized_vol_30s_bps=0.1,
            efficiency_20s=0.0, mean_zscore_30s=0.0,
            book_imbalance_5=0.01, book_imbalance_10=0.01,
            microprice_edge_bps=0.0, bid_depth_usd_5=10_000, ask_depth_usd_5=10_000,
        )
        decision = StrategyEngine(settings).evaluate(f)
        self.assertIsNone(decision.signal)
        self.assertEqual(decision.reason, "microstructure_confirmation_incomplete")
        self.assertIsNone(decision.signal)

    def test_directional_candidate_below_taker_cost_hurdle_is_research_only(self):
        settings = Settings()
        features = replace(bullish_features(), range_30s_bps=5.0)
        decision = StrategyEngine(settings).evaluate(features)
        self.assertEqual(decision.reason, "volatility_budget_below_cost")
        self.assertIsNotNone(decision.signal)
        self.assertTrue(decision.research_only)

    def test_jointly_opposing_orderbook_and_microprice_veto_signal(self):
        f = replace(
            bullish_features(),
            book_imbalance_5=-0.20,
            book_imbalance_10=-0.10,
            microprice_edge_bps=-0.20,
        )
        decision = StrategyEngine(Settings()).evaluate(f)
        self.assertIsNone(decision.signal)
        self.assertEqual(decision.reason, "microstructure_confirmation_incomplete")

    def test_transition_impulse_without_trend_can_signal(self):
        settings = Settings()
        f = MarketFeatures(
            symbol="ETHUSDT", timestamp_ms=1, mid=D("2000"), spread_bps=0.2,
            flow_5s=0.70, flow_15s=0.60, flow_prints_5s=20,
            return_5s_bps=3.0, return_15s_bps=1.0, return_30s_bps=0.5,
            range_5s_bps=4.0, range_30s_bps=80.0, realized_vol_30s_bps=7.0,
            efficiency_20s=0.20, mean_zscore_30s=0.4,
            book_imbalance_5=0.35, book_imbalance_10=0.30,
            microprice_edge_bps=0.4, bid_depth_usd_5=80_000, ask_depth_usd_5=50_000,
        )
        decision = StrategyEngine(settings).evaluate(f)
        self.assertIsNotNone(decision.signal)
        self.assertEqual(decision.signal.mode, "microprice_orderflow")
        self.assertEqual(decision.signal.holding_horizon_s, 120)


class RiskTests(unittest.TestCase):
    def test_size_respects_position_and_total_exposure_caps(self):
        settings = Settings()
        risk = RiskManager(settings)
        book = make_book()
        signal = StrategyEngine(settings).evaluate(bullish_features()).signal
        self.assertIsNotNone(signal)
        qty = risk.size_order(signal, book, D("10000"), D("10000"), {})
        self.assertLessEqual(qty * book.mid, D("1000.1"))
        self.assertGreater(qty, 0)

    def test_risk_sizing_respects_symbol_qty_step_minimum_and_market_cap(self):
        rules = {"BTCUSDT": InstrumentRules(
            "BTCUSDT", D("0.3"), D("0.6"), D("10"), D("8")
        )}
        settings = replace(Settings(), max_position_exposure_pct=0.9, max_total_exposure_pct=0.9)
        risk = RiskManager(settings, instrument_rules=rules)
        signal = Signal("BTCUSDT", "long", "trend_following", "TREND", 0.7, 30, 24, 32, 14, "test")
        qty = risk.size_order(signal, make_book(), D("10000"), D("10000"), {})
        self.assertGreaterEqual(qty, D("0.6"))
        self.assertEqual(qty % D("0.3"), D("0"))
        self.assertLessEqual(qty, D("8"))
    def test_risk_budget_includes_round_trip_costs(self):
        settings = replace(Settings(), max_position_exposure_pct=0.9, max_total_exposure_pct=0.9)
        risk = RiskManager(settings)
        book = make_book()
        signal = StrategyEngine(settings).evaluate(bullish_features()).signal
        qty = risk.size_order(signal, book, D("10000"), D("10000"), {})
        estimated_stop_cash = qty * book.mid * D(str(signal.stop_bps + signal.round_trip_cost_bps)) / D("10000")
        self.assertLessEqual(estimated_stop_cash, D("5.01"))

    def test_daily_loss_halts_new_entries(self):
        settings = Settings()
        risk = RiskManager(settings)
        signal = StrategyEngine(settings).evaluate(bullish_features()).signal
        ok, reason = risk.validate(signal, make_book(), monotonic(), D("-201"), D("9800"), {}, D("10000"))
        self.assertFalse(ok)
        self.assertEqual(reason, "daily_loss_limit")


    def test_breaker_reduced_risk_allowance_consumed_on_open_only(self):
        risk = RiskManager(Settings())
        risk.reduced_risk_entries = 3
        risk.size_order(Signal("BTCUSDT", "long", "trend_following", "TREND", 0.7, 30, 24, 32, 14, "test"),
                        make_book(), D("10000"), D("10000"), {})
        risk.size_order(Signal("BTCUSDT", "long", "trend_following", "TREND", 0.7, 30, 24, 32, 14, "test"),
                        make_book(), D("10000"), D("10000"), {})
        self.assertEqual(risk.reduced_risk_entries, 3)
        risk.register_open("BTCUSDT")
        self.assertEqual(risk.reduced_risk_entries, 2)

    def test_losing_exit_blocks_both_directions_for_symbol_cooldown(self):
        settings = Settings()
        risk = RiskManager(settings)
        base = StrategyEngine(settings).evaluate(bullish_features()).signal
        now = monotonic()
        risk.register_close(D("-1"), now, "BTCUSDT", "long", "NO_PROGRESS")
        ok, reason = risk.validate(base, make_book(), now + 1, D("0"), D("10000"), {}, D("10000"))
        self.assertFalse(ok)
        self.assertEqual(reason, "loss_reentry_cooldown")
        reverse = replace(base, side="short")
        ok, reason = risk.validate(reverse, make_book(), now + 1, D("0"), D("10000"), {}, D("10000"))
        self.assertFalse(ok)
        self.assertEqual(reason, "post_loss_symbol_cooldown")
        # Once the symbol-wide pause expires, the opposite side may be considered;
        # the original side keeps its longer NO_PROGRESS cooldown.
        fresh_book = make_book()
        fresh_book.received_at = now + settings.post_loss_symbol_cooldown_s + 1
        ok, reason = risk.validate(reverse, fresh_book, now + settings.post_loss_symbol_cooldown_s + 1,
                                   D("0"), D("10000"), {}, D("10000"))
        self.assertTrue(ok)


    def test_extreme_entry_requires_real_impulse_pullback_and_reclaim(self):
        strategy = StrategyEngine(Settings())
        # Build a prior upward impulse (100.00 -> 100.10), a pullback, then a
        # rebound. Use receive-clock timestamps because cts may stall in live data.
        path = [
            (100_000, "100.00"),
            (105_000, "100.10"),
            (110_000, "100.03"),
            (115_000, "100.04"),
        ]
        for received_ms, price in path:
            strategy._record_price(replace(
                bullish_features(), mid=D(price),
                timestamp_ms=2_000_000, received_monotonic_ms=received_ms,
            ))
        final = replace(
            bullish_features(), mid=D("100.07"),
            timestamp_ms=2_000_000, received_monotonic_ms=118_000,
            range_position_30s=0.97, range_position_60s=0.90,
            return_5s_bps=0.8, return_15s_bps=2.0,
        )
        decision = strategy.evaluate(final)
        self.assertIsNotNone(decision.signal)
        self.assertEqual(decision.signal.entry_timing, "pullback_reclaim")
        self.assertGreaterEqual(decision.signal.pullback_depth_bps, 1.5)
        self.assertLessEqual(decision.signal.pullback_depth_bps, 7.0)

    def test_short_extreme_entry_requires_impulse_pullback_and_reclaim(self):
        strategy = StrategyEngine(Settings())
        path = [
            (200_000, "100.00"),
            (205_000, "99.90"),
            (210_000, "99.97"),
            (215_000, "99.96"),
        ]
        for received_ms, price in path:
            strategy._record_price(replace(
                bullish_features(), mid=D(price),
                timestamp_ms=3_000_000, received_monotonic_ms=received_ms,
            ))
        bearish = replace(
            bullish_features(), mid=D("99.93"),
            timestamp_ms=3_000_000, received_monotonic_ms=218_000,
            flow_1s=-0.8, flow_3s=-0.7, flow_5s=-0.7, flow_15s=-0.5,
            return_5s_bps=-0.8, return_15s_bps=-2.0, return_30s_bps=-3.0,
            book_imbalance_5=-0.40, book_imbalance_10=-0.35,
            microprice_edge_bps=-0.30,
            range_position_30s=0.03, range_position_60s=0.10,
        )
        decision = strategy.evaluate(bearish)
        self.assertIsNotNone(decision.signal)
        self.assertEqual(decision.signal.side, "short")
        self.assertEqual(decision.signal.entry_timing, "pullback_reclaim")
        self.assertGreaterEqual(decision.signal.pullback_depth_bps, 1.5)

    def test_late_impulse_at_both_range_extremes_is_rejected(self):
        settings = Settings()
        strategy = StrategyEngine(settings)
        late = replace(
            bullish_features(), range_position_30s=0.98, range_position_60s=0.96,
        )
        decision = strategy.evaluate(late)
        self.assertIsNone(decision.signal)
        self.assertEqual(decision.reason, "late_move_waiting_retest")

    def test_mature_move_reduced_size_if_current_orderflow_confirms(self):
        settings = Settings()
        strategy = StrategyEngine(settings)
        mid = replace(
            bullish_features(), range_position_30s=0.90, range_position_60s=0.84,
        )
        decision = strategy.evaluate(mid)
        self.assertIsNotNone(decision.signal)
        self.assertEqual(decision.signal.entry_timing, "mature_move_reduced_size")
        self.assertLess(decision.signal.risk_multiplier, 1.0)

        slowing_price_but_aligned_orderflow = replace(
            mid, return_5s_bps=0.5, return_15s_bps=8.0,
            flow_1s=0.65, flow_3s=0.55, ofi_1s=0.60, ofi_5s=0.55,
            ofi_15s=0.40, ofi_updates_5s=6, trade_intensity_ratio=1.3,
        )
        still_confirmed = StrategyEngine(settings).evaluate(slowing_price_but_aligned_orderflow)
        self.assertIsNotNone(still_confirmed.signal)

    def test_pullback_reclaim_is_not_required_when_orderflow_confirms(self):
        features = replace(
            bullish_features(), return_5s_bps=2.0, return_15s_bps=6.0,
            range_position_30s=0.82, range_position_60s=0.78,
        )
        decision = StrategyEngine(Settings()).evaluate(features)
        self.assertIsNotNone(decision.signal)
        self.assertEqual(decision.signal.entry_timing, "orderflow_confirmation")

    def test_absorption_component_points_against_aggressive_flow(self):
        strategy = StrategyEngine(Settings())
        # Aggressive sells that fail to push price down are supportive of LONG.
        absorbed_sells = replace(
            bullish_features(), flow_1s=-0.8, flow_3s=-0.7, flow_5s=-0.7,
            return_5s_bps=2.0, return_15s_bps=1.0,
        )
        components = strategy._components(absorbed_sells)
        self.assertGreater(components["absorption"], 0)
        # Aggressive buys that fail to lift price are supportive of SHORT.
        absorbed_buys = replace(
            bullish_features(), flow_1s=0.8, flow_3s=0.7, flow_5s=0.7,
            return_5s_bps=-2.0, return_15s_bps=-1.0,
        )
        self.assertLess(strategy._components(absorbed_buys)["absorption"], 0)

    def test_transition_and_local_extreme_reduce_risk_multiplier(self):
        settings = Settings()
        transition = MarketFeatures(
            symbol="ETHUSDT", timestamp_ms=1, mid=D("2000"), spread_bps=0.2,
            flow_5s=0.70, flow_15s=0.60, flow_prints_5s=20,
            return_5s_bps=3.0, return_15s_bps=1.0, return_30s_bps=0.5,
            range_5s_bps=4.0, range_30s_bps=80.0, realized_vol_30s_bps=7.0,
            efficiency_20s=0.20, mean_zscore_30s=0.4,
            book_imbalance_5=0.35, book_imbalance_10=0.30,
            microprice_edge_bps=0.4, bid_depth_usd_5=80_000, ask_depth_usd_5=50_000,
            range_position_30s=0.90, flow_1s=0.8, flow_3s=0.7, ofi_1s=0.7,
            ofi_5s=0.65, ofi_15s=0.5, ofi_updates_5s=8, trade_intensity_ratio=1.6,
        )
        signal = StrategyEngine(settings).evaluate(transition).signal
        self.assertIsNotNone(signal)
        self.assertAlmostEqual(signal.entry_extension, 0.90, places=6)
        self.assertAlmostEqual(signal.risk_multiplier, 0.325, places=6)


class BrokerTests(unittest.TestCase):
    def test_broker_rounds_to_symbol_lot_step_and_enforces_minimum(self):
        rules = {"BTCUSDT": InstrumentRules("BTCUSDT", D("0.001"), D("0.002"), D("5"), D("2"))}
        broker = PaperBroker(D("10000"), D("0.00055"), D("1.5"), instrument_rules=rules)
        signal = Signal("BTCUSDT", "long", "trend_following", "TREND", 0.7, 30, 24, 32, 14, "test")
        # Below min qty is rejected, and a quantity that clears min qty but
        # not minimum notional is also rejected.
        self.assertIsNone(broker.open_position(signal, make_book(), D("0.0019"), monotonic()))
        self.assertIsNone(broker.open_position(signal, make_book(), D("0.0039"), monotonic()))
        position = broker.open_position(signal, make_book(), D("0.0639"), monotonic())
        self.assertIsNotNone(position)
        self.assertEqual(position.qty, D("0.063"))
    def test_execution_estimate_walks_multiple_book_levels(self):
        broker = PaperBroker(D("1000"), D("0.00055"), D("1.5"))
        book = make_book()
        top_only_cost = float(book.spread_bps) + 2 * 0.00055 * 10000 + 3.0
        actual_cost = broker.estimate_round_trip_cost_bps(book, "long", D("20"))
        self.assertIsNotNone(actual_cost)
        self.assertGreater(actual_cost, top_only_cost)

    def test_execution_rejects_size_beyond_visible_depth(self):
        broker = PaperBroker(D("1000"), D("0.00055"), D("1.5"))
        book = OrderBook("BTCUSDT", bids={D("100"): D("0.1")}, asks={D("100.01"): D("0.1")},
                         received_at=monotonic(), valid=True)
        self.assertIsNone(broker.estimate_round_trip_cost_bps(book, "long", D("1")))

    def test_open_close_charges_both_fees_once(self):
        broker = PaperBroker(D("1000"), D("0.00055"), D("1.5"))
        signal = Signal("BTCUSDT", "long", "trend_following", "TREND", 0.7, 30, 24, 32, 14, "test")
        now = monotonic()
        pos = broker.open_position(signal, make_book(), D("1"), now)
        self.assertIsNotNone(pos)
        self.assertLess(broker.balance, D("1000"))
        exit_book = make_book(bid="100.50", ask="100.52")
        closed = broker.close_position(exit_book, now + 5, "TEST")
        self.assertIsNotNone(closed)
        self.assertEqual(closed.net_pnl, closed.gross_pnl - closed.fees)
        self.assertAlmostEqual(float(broker.balance - D("1000")), float(closed.net_pnl), places=7)



class UniverseTests(unittest.TestCase):
    def test_fallback_universe_excludes_core_symbols_and_has_twenty_extras(self):
        selection = BybitUniverseDiscovery(extra_count=20).fallback(("BTCUSDT", "ETHUSDT", "SOLUSDT"))
        self.assertEqual(len(selection.symbols), 20)
        self.assertEqual(len(set(selection.symbols)), 20)
        self.assertFalse({"BTCUSDT", "ETHUSDT", "SOLUSDT"} & set(selection.symbols))
        self.assertEqual(selection.source, "static_fallback")

    def test_adaptive_horizon_shortens_in_high_volatility(self):
        settings = Settings()
        strategy = StrategyEngine(settings)
        strong = bullish_features()
        self.assertEqual(strategy.adaptive_horizon_s(strong, "TREND"), 300)
        high_vol = replace(strong, realized_vol_30s_bps=18.0)
        self.assertEqual(strategy.adaptive_horizon_s(high_vol, "TREND"), 150)
        extreme_vol = replace(strong, realized_vol_30s_bps=27.0)
        self.assertEqual(strategy.adaptive_horizon_s(extreme_vol, "TREND"), 90)
        fixed = StrategyEngine(replace(settings, adaptive_horizon_enabled=False, max_holding_s=150))
        self.assertEqual(fixed.adaptive_horizon_s(strong, "TREND"), 150)


class FeedSubscriptionTests(unittest.TestCase):
    def test_twenty_three_symbols_are_split_into_small_topic_batches(self):
        symbols = ("BTCUSDT", "ETHUSDT", "SOLUSDT") + tuple(FALLBACK_EXTRAS)
        batches = BybitPublicFeed.topic_batches(symbols, "linear", 50, 10)
        self.assertEqual(len(symbols), 23)
        self.assertEqual(len(batches), 5)
        self.assertEqual([len(batch) for batch in batches], [10, 10, 10, 10, 6])
        flattened = [topic for batch in batches for topic in batch]
        self.assertEqual(len(flattened), 46)
        self.assertEqual(len(set(flattened)), 46)
        self.assertIn("orderbook.50.AVAXUSDT", flattened)
        self.assertIn("publicTrade.AVAXUSDT", flattened)

    def test_default_sampling_and_database_are_for_v21(self):
        settings = Settings()
        self.assertEqual(__version__, "21.0.0")
        self.assertEqual(settings.db_path, "data/topai_v21_core3_paper.sqlite3")
        self.assertEqual(settings.feature_eval_interval_s, 0.25)
        self.assertEqual(settings.snapshot_interval_s, 1.0)
        self.assertTrue(settings.store_raw_trades)
        self.assertEqual(settings.max_positions, 2)
        self.assertEqual(settings.max_total_exposure_pct, 0.20)


class UniverseAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_dynamic_selection_filters_and_ranks_active_usdt_perpetuals(self):
        discovery = BybitUniverseDiscovery(extra_count=20, min_turnover=5_000_000, max_spread_bps=5.0)
        instruments = {}
        tickers = {}
        for index in range(25):
            symbol = f"ALT{index:02d}USDT"
            instruments[symbol] = {
                "symbol": symbol, "baseCoin": f"ALT{index:02d}", "quoteCoin": "USDT",
                "settleCoin": "USDT", "status": "Trading", "contractType": "LinearPerpetual",
            }
            instruments[symbol]["dummy"] = "ignored"
            turnover = 30_000_000 - index * 100_000
            spread_bps = 1.0 + index * 0.05
            if index in {23, 24}:
                turnover = 1_000_000  # below turnover threshold
            tickers[symbol] = {
                "turnover24h": str(turnover), "bid1Price": "99.99",
                "ask1Price": str(99.99 * (1 + spread_bps / 10000) / (1 - spread_bps / 20000)),
            }
        # Add contracts that must never be selected.
        instruments["BTCUSDT"] = {
            "symbol": "BTCUSDT", "baseCoin": "BTC", "quoteCoin": "USDT", "settleCoin": "USDT",
            "status": "Trading", "contractType": "LinearPerpetual",
        }
        tickers["BTCUSDT"] = {"turnover24h": "999999999", "bid1Price": "99", "ask1Price": "99.01"}
        instruments["ALTLEVUSDT"] = {
            "symbol": "ALTLEVUSDT", "baseCoin": "ALT3L", "quoteCoin": "USDT", "settleCoin": "USDT",
            "status": "Trading", "contractType": "LinearPerpetual",
        }
        tickers["ALTLEVUSDT"] = {"turnover24h": "999999999", "bid1Price": "99", "ask1Price": "99.01"}
        instruments["NVDAUSDT"] = {
            "symbol": "NVDAUSDT", "baseCoin": "NVDA", "quoteCoin": "USDT", "settleCoin": "USDT",
            "status": "Trading", "contractType": "LinearPerpetual", "symbolType": "US",
        }
        tickers["NVDAUSDT"] = {"turnover24h": "999999999", "bid1Price": "99", "ask1Price": "99.01"}

        async def fake_instruments(_session):
            return instruments

        async def fake_tickers(_session):
            return tickers

        discovery._instruments = fake_instruments
        discovery._tickers = fake_tickers
        selected = await discovery.discover(exclude=("ETHUSDT", "SOLUSDT"))
        self.assertEqual(selected.source, "bybit_dynamic")
        self.assertEqual(len(selected.symbols), 20)
        self.assertEqual(len(set(selected.symbols)), 20)
        self.assertNotIn("BTCUSDT", selected.symbols)
        self.assertNotIn("ALTLEVUSDT", selected.symbols)
        self.assertNotIn("NVDAUSDT", selected.symbols)
        self.assertEqual(selected.symbols[0], "ALT00USDT")


class PostOnlyResearchTests(unittest.TestCase):
    def test_shadow_post_only_requires_queue_volume_and_records_markouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(maker_queue_ahead_multiplier=1.0, maker_order_ttl_s=5.0)
            store = SQLiteStore(str(Path(tmp) / "maker.sqlite3"), settings.max_raw_trades)
            research = PostOnlyResearch(settings, store)
            signal = StrategyEngine(settings).evaluate(bullish_features()).signal
            book = make_book()
            order_id = research.submit(book, signal, D("2"), now=100.0)
            self.assertIsNotNone(order_id)
            # First 10 contracts clear visible queue; 1 contract partially fills us.
            research.on_trade(TradePrint("BTCUSDT", "Sell", D("99.99"), D("11"), 1_000_000), now=101.0)
            # Another unit fills the rest.
            research.on_trade(TradePrint("BTCUSDT", "Sell", D("99.99"), D("1"), 1_001_000), now=102.0)
            self.assertEqual(research.filled_count, 1)
            self.assertAlmostEqual(research.filled["BTCUSDT"][0].filled_monotonic, 101.5, places=6)
            moved = OrderBook("BTCUSDT", bids={D("100.10"): D("20")}, asks={D("100.12"): D("20")},
                              received_at=monotonic(), valid=True)
            for t in (107.1, 117.1, 132.1, 162.1):
                research.on_book(moved, now=t)
            row = store.conn.execute("SELECT status,filled_qty,markout_5s_net_bps,markout_60s_net_bps FROM post_only_probes WHERE id=?",
                                     (order_id,)).fetchone()
            self.assertEqual(row["status"], "filled")
            self.assertEqual(D(row["filled_qty"]), D("2"))
            self.assertIsNotNone(row["markout_5s_net_bps"])
            self.assertIsNotNone(row["markout_60s_net_bps"])
            store.close()

    def test_shadow_markout_exit_uses_size_aware_vwap_and_slippage(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(db_path=str(Path(tmp) / "maker-vwap.sqlite3"))
            store = SQLiteStore(settings.db_path, settings.max_raw_trades)
            research = PostOnlyResearch(settings, store)
            book = make_book()
            vwap = research._exit_vwap(book, "bid", D("15"))
            self.assertIsNotNone(vwap)
            self.assertLess(vwap, book.best_bid)
            self.assertIsNone(research._exit_vwap(book, "bid", D("1000")))
            store.finish(D("10000"), D("10000"))
            store.close()

    def test_shadow_probe_is_throttled_to_avoid_repeated_identical_quotes(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(maker_order_ttl_s=5.0, maker_probe_cooldown_s=15.0)
            store = SQLiteStore(str(Path(tmp) / "maker-throttle.sqlite3"), settings.max_raw_trades)
            research = PostOnlyResearch(settings, store)
            signal = StrategyEngine(settings).evaluate(bullish_features()).signal
            book = make_book()
            first = research.submit(book, signal, D("1"), now=100.0)
            second = research.submit(book, signal, D("1"), now=101.0)
            self.assertIsNotNone(first)
            self.assertIsNone(second)
            research.on_book(book, now=106.0)  # expire the original shadow quote
            third = research.submit(book, signal, D("1"), now=116.0)
            self.assertIsNotNone(third)
            self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM post_only_probes").fetchone()[0], 2)
            store.close()

    def test_duplicate_public_trade_id_does_not_consume_shadow_queue_twice(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(maker_queue_ahead_multiplier=1.0, maker_order_ttl_s=10.0)
            store = SQLiteStore(str(Path(tmp) / "maker-dedup.sqlite3"), settings.max_raw_trades)
            research = PostOnlyResearch(settings, store)
            signal = StrategyEngine(settings).evaluate(bullish_features()).signal
            order_id = research.submit(make_book(), signal, D("5"), now=100.0)
            trade = TradePrint("BTCUSDT", "Sell", D("99.99"), D("12"), 1_000_000, "same-id")
            research.on_trade(trade, now=101.0)
            research.on_trade(trade, now=101.1)
            row = store.conn.execute("SELECT filled_qty,queue_ahead_remaining FROM post_only_probes WHERE id=?",
                                     (order_id,)).fetchone()
            self.assertEqual(D(row["filled_qty"]), D("2"))
            self.assertEqual(D(row["queue_ahead_remaining"]), D("0"))
            store.close()

    def test_partial_fill_expiring_on_trade_is_retained_for_markout(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(maker_queue_ahead_multiplier=1.0, maker_order_ttl_s=5.0)
            store = SQLiteStore(str(Path(tmp) / "maker-partial-expiry.sqlite3"), settings.max_raw_trades)
            research = PostOnlyResearch(settings, store)
            signal = StrategyEngine(settings).evaluate(bullish_features()).signal
            order_id = research.submit(make_book(), signal, D("5"), now=10.0)
            research.on_trade(TradePrint("BTCUSDT", "Sell", D("99.99"), D("12"), 1_000_000, "partial"), now=11.0)
            self.assertEqual(research.pending["BTCUSDT"][0].filled_qty, D("2"))
            research.on_trade(TradePrint("BTCUSDT", "Sell", D("99.99"), D("1"), 1_001_000, "after-expiry"), now=15.1)
            self.assertNotIn("BTCUSDT", research.pending)
            self.assertEqual(len(research.filled["BTCUSDT"]), 1)
            self.assertEqual(research.filled["BTCUSDT"][0].status, "partial_expired")
            moved = OrderBook("BTCUSDT", bids={D("100.10"): D("20")}, asks={D("100.12"): D("20")},
                              received_at=monotonic(), valid=True)
            research.on_book(moved, now=16.1)
            row = store.conn.execute("SELECT status,filled_qty,markout_5s_net_bps FROM post_only_probes WHERE id=?",
                                     (order_id,)).fetchone()
            self.assertEqual(row["status"], "partial_expired")
            self.assertEqual(D(row["filled_qty"]), D("2"))
            self.assertIsNotNone(row["markout_5s_net_bps"])
            store.close()

    def test_shadow_post_only_unfilled_order_expires(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(maker_order_ttl_s=5.0)
            store = SQLiteStore(str(Path(tmp) / "maker.sqlite3"), settings.max_raw_trades)
            research = PostOnlyResearch(settings, store)
            signal = StrategyEngine(settings).evaluate(bullish_features()).signal
            order_id = research.submit(make_book(), signal, D("1"), now=10.0)
            research.on_book(make_book(), now=15.1)
            row = store.conn.execute("SELECT status,filled_qty FROM post_only_probes WHERE id=?", (order_id,)).fetchone()
            self.assertEqual(row["status"], "unfilled")
            self.assertEqual(D(row["filled_qty"]), D("0"))
            store.close()


class PositionManagerTests(unittest.TestCase):
    def test_take_profit_barrier_closes_position(self):
        settings = Settings()
        broker = PaperBroker(D("1000"), D("0.00055"), D("1.5"))
        signal = Signal("BTCUSDT", "long", "trend_following", "TREND", 0.7, 30, 20, 30, 14, "test")
        now = monotonic()
        position = broker.open_position(signal, make_book(), D("1"), now)
        self.assertIsNotNone(position)
        reason = PositionManager(settings).evaluate(
            position, make_book(bid="100.30", ask="100.32"), bullish_features(), now + 10
        )
        self.assertEqual(reason, "TAKE_PROFIT")

    def test_fast_failure_exits_stale_adverse_position(self):
        settings = Settings()
        broker = PaperBroker(D("1000"), D("0.00055"), D("1.5"))
        signal = Signal("BTCUSDT", "long", "trend_following", "TREND", 0.7, 30, 24, 32, 14, "test")
        now = monotonic()
        position = broker.open_position(signal, make_book(), D("1"), now)
        self.assertIsNotNone(position)
        adverse_book = make_book(bid="99.80", ask="99.82")
        reason = PositionManager(settings).evaluate(
            position, adverse_book, bullish_features(), now + 60.01
        )
        self.assertEqual(reason, "EARLY_INVALIDATION")

    def test_trailing_stop_locks_a_cost_cushion_after_profit_retracement(self):
        settings = Settings()
        broker = PaperBroker(D("1000"), D("0.00055"), D("1.5"))
        signal = Signal("BTCUSDT", "long", "trend_following", "TREND", 0.7, 50, 40, 32, 14, "test")
        now = monotonic()
        position = broker.open_position(signal, make_book(), D("1"), now)
        self.assertIsNotNone(position)
        manager = PositionManager(settings)

        def book_at_move(move_bps: float) -> OrderBook:
            bid = position.entry_price * (D("1") + D(str(move_bps)) / D("10000"))
            ask = bid + D("0.02")
            return OrderBook("BTCUSDT", bids={bid: D("20")}, asks={ask: D("20")},
                             received_at=monotonic(), valid=True)

        # Establish a 25 bps MFE, then a modest pullback that crosses the new
        # trailing level while remaining above 1.10x estimated round-trip costs.
        self.assertIsNone(manager.evaluate(position, book_at_move(25.0), bullish_features(), now + 1))
        self.assertGreater(position.mfe_bps, position.round_trip_cost_bps * settings.trailing_activation_cost_multiple)
        self.assertIsNone(manager.evaluate(position, book_at_move(22.0), bullish_features(), now + 2))
        reason = manager.evaluate(position, book_at_move(21.0), bullish_features(), now + 3)
        self.assertEqual(reason, "TRAILING_STOP")
        self.assertGreater(21.0, position.round_trip_cost_bps * settings.trailing_profit_lock_cost_multiple)

    def test_trailing_stop_does_not_trigger_before_activation(self):
        settings = Settings()
        broker = PaperBroker(D("1000"), D("0.00055"), D("1.5"))
        signal = Signal("BTCUSDT", "long", "trend_following", "TREND", 0.7, 30, 24, 32, 14, "test")
        now = monotonic()
        position = broker.open_position(signal, make_book(), D("1"), now)
        self.assertIsNotNone(position)
        bid = position.entry_price * D("1.00010")
        book = OrderBook("BTCUSDT", bids={bid: D("20")}, asks={bid + D("0.02"): D("20")},
                         received_at=monotonic(), valid=True)
        self.assertIsNone(PositionManager(settings).evaluate(position, book, bullish_features(), now + 10))


class FeedTests(unittest.TestCase):
    def test_public_trade_parser_stamps_local_receive_clock(self):
        feed = BybitPublicFeed(("BTCUSDT",))
        events = feed.process_message({
            "topic": "publicTrade.BTCUSDT",
            "data": [{"s": "BTCUSDT", "S": "Buy", "p": "100", "v": "0.1", "T": 1000, "i": "x"}],
        })
        self.assertEqual(len(events), 1)
        trade = events[0][1]
        self.assertGreater(trade.received_monotonic_ms, 0)
        self.assertEqual(trade.timestamp_ms, 1000)

    def test_orderbook_uses_matching_engine_cts_for_trade_alignment(self):
        feed = BybitPublicFeed(("BTCUSDT",))
        snap = {"topic": "orderbook.50.BTCUSDT", "type": "snapshot", "ts": 1005,
                "cts": 1000, "data": {"u": 10, "seq": 1,
                                        "b": [["100", "2"]], "a": [["101", "3"]]}}
        events = feed.process_message(snap)
        self.assertEqual(len(events), 1)
        self.assertEqual(feed.books["BTCUSDT"].exchange_ts_ms, 1000)

    def test_snapshot_delta_and_duplicate_delta(self):
        feed = BybitPublicFeed(("BTCUSDT",))
        snap = {"topic": "orderbook.50.BTCUSDT", "type": "snapshot", "ts": 1000,
                "data": {"u": 10, "seq": 1, "b": [["100", "2"], ["99", "1"]],
                         "a": [["101", "3"], ["102", "1"]]}}
        events = feed.process_message(snap)
        self.assertEqual(len(events), 1)
        book = feed.books["BTCUSDT"]
        self.assertTrue(book.valid)
        delta = {"topic": "orderbook.50.BTCUSDT", "type": "delta", "ts": 1001,
                 "data": {"u": 11, "seq": 2, "b": [["99", "0"], ["100.5", "4"]], "a": []}}
        feed.process_message(delta)
        self.assertNotIn(D("99"), book.bids)
        self.assertIn(D("100.5"), book.bids)
        feed.process_message(delta)  # duplicate update id is ignored, not applied twice
        self.assertTrue(book.valid)
        self.assertEqual(book.update_id, 11)

    def test_invalid_delta_forces_resync_instead_of_leaving_a_wedged_book(self):
        feed = BybitPublicFeed(("BTCUSDT",), "linear", 50)
        snap = {"topic": "orderbook.50.BTCUSDT", "type": "snapshot", "ts": 1000,
                "cts": 1000, "data": {"u": 10, "seq": 10,
                "b": [["100", "2"]], "a": [["101", "2"]]}}
        feed.process_message(snap)
        corrupt = {"topic": "orderbook.50.BTCUSDT", "type": "delta", "ts": 1001,
                   "cts": 1001, "data": {"u": 11, "seq": 11,
                   "b": [["102", "2"]], "a": []}}
        with self.assertRaises(ConnectionError):
            feed.process_message(corrupt)
        self.assertFalse(feed.books["BTCUSDT"].valid)

    def test_u1_delta_is_replacement_snapshot_not_invalidation(self):
        feed = BybitPublicFeed(("BTCUSDT",))
        first = {"topic": "orderbook.50.BTCUSDT", "type": "snapshot", "ts": 1000,
                 "data": {"u": 100, "seq": 10, "b": [["100", "2"], ["99", "1"]],
                          "a": [["101", "3"], ["102", "1"]]}}
        feed.process_message(first)
        book = feed.books["BTCUSDT"]
        self.assertTrue(book.valid)
        reset = {"topic": "orderbook.50.BTCUSDT", "type": "delta", "ts": 2000,
                 "data": {"u": 1, "seq": 1, "b": [["110", "4"]], "a": [["111", "5"]]}}
        events = feed.process_message(reset)
        self.assertEqual(len(events), 1)
        self.assertTrue(book.valid)
        self.assertEqual(book.update_id, 1)
        self.assertEqual(book.best_bid, D("110"))
        self.assertEqual(book.best_ask, D("111"))
        self.assertNotIn(D("100"), book.bids)
        self.assertEqual(feed.book_resets["BTCUSDT"], 1)
        self.assertEqual(feed.snapshots_received["BTCUSDT"], 2)

    def test_u1_reset_recovers_an_invalid_orderbook(self):
        feed = BybitPublicFeed(("ETHUSDT",))
        book = feed.books["ETHUSDT"]
        self.assertFalse(book.valid)
        reset = {"topic": "orderbook.50.ETHUSDT", "type": "delta", "ts": 2000,
                 "data": {"u": 1, "seq": 1, "b": [["2000", "2"]], "a": [["2001", "3"]]}}
        events = feed.process_message(reset)
        self.assertEqual(len(events), 1)
        self.assertTrue(book.valid)
        self.assertEqual(book.best_bid, D("2000"))


class ServiceTests(unittest.TestCase):
    def test_strategy_cost_rejected_candidate_is_shadowed_but_never_taker_filled(self):
        class FakeFeatures:
            def on_book(self, book):
                return replace(bullish_features(book.symbol), range_30s_bps=5.0)
            def latest(self, symbol):
                return replace(bullish_features(symbol), range_30s_bps=5.0)
            def on_trade(self, trade):
                return None

        class SpyResearch:
            def __init__(self):
                self.calls = 0
            def submit(self, book, signal, qty, now):
                self.calls += 1
                return 1
            def on_book(self, book, now=None):
                return None
            def summary(self):
                return "POST_ONLY_SHADOW created=1"

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(db_path=str(Path(tmp) / "research-only.sqlite3"))
            store = SQLiteStore(settings.db_path, settings.max_raw_trades)
            broker = PaperBroker(D("10000"), D(str(settings.fee_rate)), D(str(settings.slippage_bps)))
            broker.estimate_round_trip_cost_bps = lambda *_args: (_ for _ in ()).throw(
                AssertionError("research-only candidates must never enter the taker cost path")
            )
            spy = SpyResearch()
            service = PaperTradingService(
                settings, FakeFeatures(), StrategyEngine(settings), RiskManager(settings),
                PositionManager(settings), broker, store, lambda _msg: None, spy,
            )
            now = monotonic()
            service.last_observation_at["BTCUSDT"] = now
            service.on_book(make_book(), now)
            self.assertEqual(spy.calls, 1)
            self.assertEqual(len(broker.positions), 0)
            # Research-only candidates are sampled at the ordinary cadence; they
            # must not force a DB write every 250ms and inflate the session ledger.
            self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM market_observations").fetchone()[0], 0)
            self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM trade_decisions").fetchone()[0], 0)
            store.finish(broker.balance, broker.balance)
            store.close()

    def test_maker_shadow_is_probed_even_when_taker_cost_gate_rejects(self):
        class FakeFeatures:
            def on_book(self, book):
                return bullish_features(book.symbol)
            def latest(self, symbol):
                return bullish_features(symbol)
            def on_trade(self, trade):
                return None

        class SpyResearch:
            def __init__(self):
                self.calls = 0
            def submit(self, book, signal, qty, now):
                self.calls += 1
                return 1
            def on_book(self, book, now=None):
                return None
            def summary(self):
                return "POST_ONLY_SHADOW created=1"

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(db_path=str(Path(tmp) / "shadow-before-cost.sqlite3"))
            store = SQLiteStore(settings.db_path, settings.max_raw_trades)
            broker = PaperBroker(D("10000"), D(str(settings.fee_rate)), D(str(settings.slippage_bps)))
            broker.estimate_round_trip_cost_bps = lambda *_args: 200.0
            spy = SpyResearch()
            service = PaperTradingService(
                settings, FakeFeatures(), StrategyEngine(settings), RiskManager(settings),
                PositionManager(settings), broker, store, lambda _msg: None, spy,
            )
            service.on_book(make_book(), monotonic())
            self.assertEqual(spy.calls, 1)
            self.assertEqual(len(broker.positions), 0)
            reason = store.conn.execute("SELECT reason FROM trade_decisions ORDER BY id DESC LIMIT 1").fetchone()[0]
            self.assertEqual(reason, "execution_cost_erases_edge")
            store.finish(broker.balance, broker.balance)
            store.close()

    def test_service_opens_only_paper_position_and_persists_decision(self):
        class FakeFeatures:
            def on_book(self, book):
                return bullish_features(book.symbol)
            def latest(self, symbol):
                return bullish_features(symbol)
            def on_trade(self, trade):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(db_path=str(Path(tmp) / "service.sqlite3"))
            store = SQLiteStore(settings.db_path, 10000)
            broker = PaperBroker(D("10000"), D(str(settings.fee_rate)), D(str(settings.slippage_bps)))
            strategy = StrategyEngine(settings)
            service = PaperTradingService(settings, FakeFeatures(), strategy, RiskManager(settings),
                                          PositionManager(settings), broker, store, lambda _msg: None)
            messages = service.on_book(make_book(), monotonic())
            self.assertEqual(len(broker.positions), 1)
            self.assertTrue(any("PAPER_OPEN" in msg for msg in messages))
            row = store.conn.execute("SELECT accepted,reason FROM trade_decisions ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(row[0], 1)
            self.assertEqual(row[1], "signal_opened")
            self.assertTrue(any("session_pnl=" in line for line in service.health_summary(60)))
            for symbol in list(broker.positions):
                broker.close_position(make_book(bid="100.5", ask="100.52"), monotonic() + 3, "TEST")
            store.finish(broker.balance, broker.balance)
            store.close()


    def test_daily_loss_guard_uses_unrealized_mark_to_market_pnl(self):
        class FakeFeatures:
            def on_book(self, book):
                return bullish_features(book.symbol)
            def latest(self, symbol):
                return bullish_features(symbol)
            def on_trade(self, trade):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            settings = replace(Settings(daily_loss_limit_pct=0.005),
                               db_path=str(Path(tmp) / "mtm.sqlite3"))
            store = SQLiteStore(settings.db_path, settings.max_raw_trades)
            broker = PaperBroker(D("1000"), D(str(settings.fee_rate)), D(str(settings.slippage_bps)))
            service = PaperTradingService(settings, FakeFeatures(), StrategyEngine(settings),
                                          RiskManager(settings), PositionManager(settings),
                                          broker, store, lambda _msg: None)
            now = monotonic()
            signal = Signal("BTCUSDT", "long", "trend_following", "TREND", 0.7,
                            30, 200, 300, 14, "test")
            opened = broker.open_position(signal, make_book(), D("40"), now)
            self.assertIsNotNone(opened)
            adverse = make_book(bid="99.80", ask="99.82")
            service.books["BTCUSDT"] = adverse
            daily_pnl, stale = service._daily_mark_to_market_pnl(monotonic())
            self.assertFalse(stale)
            self.assertLess(daily_pnl, D("-5"))
            ok, reason = service.risk.validate(signal, adverse, monotonic(), daily_pnl,
                                               broker.balance, broker.positions, broker.initial_balance)
            self.assertFalse(ok)
            self.assertEqual(reason, "daily_loss_limit")
            store.close()


class StorageTests(unittest.TestCase):
    def test_store_persists_decision_and_finishes_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(str(Path(tmp) / "test.sqlite3"), 10000)
            store.set_initial_balance(D("10000"))
            f = bullish_features()
            decision = StrategyEngine(Settings()).evaluate(f)
            store.save_observation(make_book(), f.to_dict(), decision)
            count = store.conn.execute("SELECT COUNT(*) FROM trade_decisions").fetchone()[0]
            self.assertEqual(count, 1)
            observation = store.conn.execute(
                "SELECT ts,features_json FROM market_observations ORDER BY id DESC LIMIT 1"
            ).fetchone()
            decision_row = store.conn.execute(
                "SELECT ts,features_json FROM trade_decisions ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(observation[0], decision_row[0])
            self.assertIn("timestamp_ms", observation[1])
            self.assertEqual(decision_row[1], "{}")
            broker = PaperBroker(D("10000"), D("0.00055"), D("1.5"))
            signal = replace(decision.signal, entry_timing="pullback_reclaim", pullback_depth_bps=4.25)
            opened = broker.open_position(signal, make_book(), D("1"), monotonic())
            self.assertIsNotNone(opened)
            opened.entry_features = f.to_dict()
            closed = broker.close_position(make_book(bid="100.50", ask="100.52"), monotonic() + 5, "TEST")
            self.assertIsNotNone(closed)
            store.save_closed_trade(closed, broker.balance)
            trade_row = store.conn.execute("SELECT entry_timing,pullback_depth_bps FROM trades ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(trade_row["entry_timing"], "pullback_reclaim")
            self.assertAlmostEqual(trade_row["pullback_depth_bps"], 4.25, places=2)
            trade_count = store.conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
            self.assertEqual(trade_count, 1)
            store.finish(broker.balance, broker.balance)
            store.close()
            conn = __import__("sqlite3").connect(Path(tmp) / "test.sqlite3")
            self.assertEqual(conn.execute("SELECT status FROM sessions").fetchone()[0], "stopped")
            conn.close()

    def test_strategy_replay_reads_legacy_export_features_from_decision_ledger(self):
        import sqlite3
        from topai_scalper.research.strategy_replay import _feature_rows
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE market_observations (id INTEGER, session_id INTEGER, symbol TEXT, ts TEXT, mid TEXT)")
        conn.execute("CREATE TABLE trade_decisions (id INTEGER, session_id INTEGER, symbol TEXT, ts TEXT, features_json TEXT)")
        conn.execute("INSERT INTO trade_decisions VALUES(1,1,'BTCUSDT','now','{\"symbol\":\"BTCUSDT\",\"timestamp_ms\":123,\"mid\":\"100\"}')")
        rows, source = _feature_rows(conn, 1)
        self.assertEqual(len(rows), 1)
        self.assertIn("trade_decisions.features_json", source)
        conn.close()

    def test_database_lock_is_released_even_if_final_flush_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "flush-fails.sqlite3")
            first = SQLiteStore(path, 10_000)
            with patch.object(first, "flush_raw_trades", side_effect=RuntimeError("flush failed")):
                with self.assertRaisesRegex(RuntimeError, "flush failed"):
                    first.close()
            second = SQLiteStore(path, 10_000)
            second.finish(D("10000"), D("10000"))
            second.close()

    def test_database_process_lock_prevents_two_bots_sharing_one_paper_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "locked.sqlite3")
            first = SQLiteStore(path, 10000)
            with self.assertRaisesRegex(RuntimeError, "already owns database"):
                SQLiteStore(path, 10000)
            first.finish(D("10000"), D("10000"))
            first.close()
            second = SQLiteStore(path, 10000)
            second.finish(D("10000"), D("10000"))
            second.close()

    def test_startup_marks_abandoned_sessions_interrupted_and_archives_orphan_positions(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "recovery.sqlite3")
            first = SQLiteStore(path, 10000)
            first.conn.execute(
                "INSERT INTO paper_positions(symbol,session_id,side,qty,entry_price,opened_at,mode,features_json) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("BTCUSDT", first.session_id, "long", "0.001", "100000", utc_now(), "trend", "{}"),
            )
            first.conn.commit()
            first.close()  # Simulates a process that closed SQLite without finishing its session.
            second = SQLiteStore(path, 10000)
            conn = sqlite3.connect(path)
            status = conn.execute("SELECT status FROM sessions WHERE id=?", (first.session_id,)).fetchone()[0]
            self.assertEqual(status, "interrupted")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paper_positions").fetchone()[0], 0)
            events = {row[0] for row in conn.execute("SELECT event FROM bot_events")}
            self.assertIn("ORPHANED_PAPER_POSITIONS", events)
            self.assertIn("INTERRUPTED_SESSIONS_RECOVERED", events)
            conn.close()
            second.finish(D("10000"), D("10000"))
            second.close()

    def test_edge_study_reports_forward_mfe_and_mae(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "edge.sqlite3"
            conn = __import__("sqlite3").connect(db)
            conn.executescript("""
                CREATE TABLE sessions(id INTEGER PRIMARY KEY);
                INSERT INTO sessions(id) VALUES(1);
                CREATE TABLE market_observations(
                    id INTEGER PRIMARY KEY, session_id INTEGER, ts TEXT, symbol TEXT, mid TEXT,
                    features_json TEXT, regime TEXT, score REAL, decision TEXT, accepted INTEGER,
                    candidate_side TEXT, candidate_mode TEXT
                );
            """)
            prices = [(0, 100.0), (10_000, 100.2), (20_000, 99.9),
                      (30_000, 100.1), (40_000, 100.0)]
            for i, (ts, mid) in enumerate(prices, start=1):
                candidate = ("long", "trend_following") if ts == 0 else (None, None)
                features = json.dumps({"timestamp_ms": ts + 1_000_000, "mid": mid, "spread_bps": 0.1})
                conn.execute(
                    "INSERT INTO market_observations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (i, 1, f"2026-10-31T00:00:{ts/1000:06.3f}+00:00", "BTCUSDT", str(mid),
                     features, "TREND", 0.5, "signal_opened" if ts == 0 else "no_signal",
                     int(ts == 0), candidate[0], candidate[1]),
                )
            conn.commit()
            conn.close()
            report = run_study(str(db), None, 0.00055, 1.5)
            self.assertIn("avg MFE", report)
            self.assertIn("avg MAE", report)
            self.assertIn("MFE>cost", report)
            self.assertIn("trend_following", report)
            self.assertIn("trend_following | 10s | yes | 1 | 20.00 | 20.00 | 0.00", report)

    def test_wal_safe_backup_is_integrity_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            source_path = Path(tmp) / "active.sqlite3"
            backup_path = Path(tmp) / "backups" / "snapshot.sqlite3"
            store = SQLiteStore(str(source_path), 10000)
            store.set_initial_balance(D("10000"))
            store.event("INFO", "BACKUP_TEST", "written while WAL mode is active")
            message = backup_database(str(source_path), str(backup_path))
            self.assertIn("integrity_check=ok", message)
            conn = __import__("sqlite3").connect(backup_path)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM bot_events").fetchone()[0], 1)
            conn.close()
            store.close()


if __name__ == "__main__":
    unittest.main()
