from __future__ import annotations

import asyncio
import logging
import signal
import time
from dataclasses import replace
from decimal import Decimal

from topai_scalper.application.features import FeatureEngine
from topai_scalper.application.position_manager import PositionManager
from topai_scalper.application.risk import RiskManager
from topai_scalper.application.service import PaperTradingService
from topai_scalper.application.strategy import StrategyEngine
from topai_scalper.config import Settings
from topai_scalper.infrastructure.bybit_feed import BybitPublicFeed
from topai_scalper.infrastructure.paper_broker import PaperBroker
from topai_scalper.infrastructure.post_only_research import PostOnlyResearch
from topai_scalper.infrastructure.universe import BybitUniverseDiscovery, fetch_instrument_rules
from topai_scalper.infrastructure.sqlite_store import SQLiteStore
from topai_scalper.infrastructure.telegram import TelegramNotifier


def _install_signal_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass


async def run() -> None:
    settings = Settings.from_env()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("topai.v21")
    base_symbols = settings.symbols
    universe_source = "configured_core_only"
    universe_rows = ()
    if settings.universe_enabled and settings.universe_extra_count > 0 and settings.category == "linear":
        discovery = BybitUniverseDiscovery(
            extra_count=settings.universe_extra_count,
            min_turnover=settings.universe_min_turnover_24h_usd,
            max_spread_bps=settings.universe_max_spread_bps,
            timeout_s=settings.universe_http_timeout_s,
        )
        try:
            selection = await discovery.discover(exclude=base_symbols)
        except Exception as exc:
            log_message = f"Universe discovery failed; using static fallback: {type(exc).__name__}: {exc}"
            log.warning(log_message)
            selection = discovery.fallback(exclude=base_symbols)
        all_symbols = tuple(dict.fromkeys((*base_symbols, *selection.symbols)))
        settings = replace(settings, symbols=all_symbols)
        universe_source, universe_rows = selection.source, selection.rows
    elif settings.universe_enabled and settings.category != "linear":
        log.warning("Dynamic USDT-perpetual universe is only available for BYBIT_CATEGORY=linear; using configured symbols")
    # Instrument quantity filters are public metadata. Use venue lot steps when
    # available; do not silently pretend a generic decimal step is exchange-valid.
    instrument_rules = {}
    try:
        instrument_rules = await fetch_instrument_rules(
            settings.symbols, settings.category, settings.universe_http_timeout_s,
        )
    except Exception as exc:
        log.warning(
            "Instrument rules REST lookup failed; generic PAPER quantity fallback will be used: %s: %s",
            type(exc).__name__, exc,
        )
    missing_rules = sorted(set(settings.symbols) - set(instrument_rules))
    if missing_rules:
        log.warning("No instrument lot filters for %s; generic PAPER quantity fallback applies to these symbols",
                    ",".join(missing_rules))

    # Explicit hard stop: this app only constructs the public feed and paper broker.
    log.warning("PAPER-ONLY build v21.0.0; authenticated/private exchange APIs are not implemented")
    log.info("Universe source=%s core=%s extra=%s", universe_source, ",".join(base_symbols), ",".join(settings.symbols[len(base_symbols):]))

    store = SQLiteStore(settings.db_path, settings.max_raw_trades)
    broker = PaperBroker(
        initial_balance=Decimal(str(settings.paper_balance)),
        fee_rate=Decimal(str(settings.fee_rate)),
        slippage_bps=Decimal(str(settings.slippage_bps)),
        instrument_rules=instrument_rules,
    )
    store.set_initial_balance(broker.initial_balance)
    notifier = TelegramNotifier(settings.telegram_token, settings.telegram_chat_id)
    await notifier.start()
    features = FeatureEngine(settings.symbols)
    strategy = StrategyEngine(settings)
    risk = RiskManager(settings, instrument_rules=instrument_rules)
    positions = PositionManager(settings)
    maker_research = PostOnlyResearch(settings, store) if settings.maker_shadow_enabled else None
    service = PaperTradingService(settings, features, strategy, risk, positions, broker, store, notifier.send, maker_research)
    feed = BybitPublicFeed(settings.symbols, settings.category, settings.orderbook_depth)
    stop = asyncio.Event()
    _install_signal_handlers(stop)

    startup = (
        f"🤖 TopAI Scalper v21.0.0 запущен (PAPER ONLY)\n"
        f"Символы: {', '.join(settings.symbols)}\n"
        f"Баланс: {broker.balance:.2f} USDT\n"
        f"Архитектура: layered / regime-aware\n"
        f"Вселенная: {universe_source} ({len(settings.symbols)} символов)\n"
        f"SQLite: {settings.db_path}"
    )
    log.info(startup.replace("\n", " | "))
    notifier.send(startup)
    store.event("INFO", "SESSION_START", f"version=v21.0.0;universe={universe_source};symbols={','.join(settings.symbols)};category={settings.category}")
    if instrument_rules:
        store.event("INFO", "INSTRUMENT_RULES_LOADED", ";".join(
            f"{symbol}:qty_step={rule.qty_step}:min_qty={rule.min_order_qty}:"
            f"min_notional={rule.min_notional}:max_market_qty={rule.max_market_order_qty}:tick={rule.tick_size}"
            for symbol, rule in sorted(instrument_rules.items())
        ))
    if missing_rules:
        store.event("WARNING", "INSTRUMENT_RULES_FALLBACK", ",".join(missing_rules))
    if universe_rows:
        store.event("INFO", "UNIVERSE_SELECTION", ";".join(
            f"{row.symbol}:turnover24h={row.turnover_24h:.0f}:spread_bps={row.spread_bps:.2f}"
            for row in universe_rows
        ))

    async def consume() -> None:
        async for kind, data in feed.events():
            if kind == "trade":
                service.on_trade(data)
            elif kind == "book":
                for message in service.on_book(data):
                    log.info("%s", message)
                    store.event("INFO", message.split(" ", 1)[0], message)
            if stop.is_set():
                return

    async def health_loop() -> None:
        last_report = time.monotonic()
        last_warning = 0.0
        last_issue_signature: tuple[str, ...] = ()
        while not stop.is_set():
            await asyncio.sleep(10)
            now = time.monotonic()
            feed_health = feed.health()
            issues = service.health_issues()
            age = feed_health["message_age_s"]
            if not feed_health["connected"]:
                issues.append("Bybit public WebSocket disconnected")
            elif age is not None and age > 45:
                issues.append(f"No WebSocket messages for {age:.0f}s")
            if feed_health.get("subscription_error"):
                issues.append(f"Bybit subscription error: {feed_health['subscription_error']}")
            signature = tuple(issues)
            if signature != last_issue_signature:
                if issues:
                    for issue in issues:
                        log.warning("HEALTH_WARNING %s", issue)
                elif last_issue_signature:
                    log.info("HEALTH_RECOVERED")
                last_issue_signature = signature
            if issues and now - last_warning >= settings.health_interval_s:
                notifier.send("⚠️ TopAI Scalper v21.0.0 — предупреждение\n" + "\n".join(issues[:8]))
                last_warning = now
            if now - last_report >= settings.health_interval_s:
                age_text = "never" if age is None else f"{age:.1f}s"
                book_diag = ",".join(
                    f"{symbol}:age={feed_health['book_age_s'].get(symbol) if feed_health['book_age_s'].get(symbol) is not None else 'na'}s/"
                    f"snap={feed_health['snapshots_received'].get(symbol, 0)}/"
                    f"delta={feed_health['deltas_received'].get(symbol, 0)}/"
                    f"reset={feed_health['book_resets'].get(symbol, 0)}"
                    for symbol in settings.symbols
                )
                feed_line = (
                    f"FEED connected={'YES' if feed_health['connected'] else 'NO'} "
                    f"sub_ack={'YES' if feed_health['subscription_acknowledged'] else 'NO'} "
                    f"sub_requests={feed_health['subscription_acks_received']}/{feed_health['subscription_acks_expected']} "
                    f"attempts={feed_health['attempts']} successes={feed_health['successes']} "
                    f"reconnects={feed_health['reconnects']} messages={feed_health['messages']} "
                    f"last_message_age={age_text} book_diag=[{book_diag}] "
                    f"last_error={feed_health['last_error'] or 'none'}"
                )
                report_lines = [feed_line, *service.health_summary(now - last_report)]
                report = "\n".join(report_lines)
                log.info("\n%s", report)
                store.event("INFO", "HEALTH_SUMMARY", report)
                # One consolidated Telegram message per report interval. Feed and
                # per-symbol market diagnostics fit comfortably in a single message.
                notifier.send("🩺 TopAI Scalper v21.0.0 — сводка PAPER\n" + report[:3800])
                last_report = now

    consume_task = asyncio.create_task(consume(), name="market-data-consumer")
    health_task = asyncio.create_task(health_loop(), name="health-monitor")
    stop_task = asyncio.create_task(stop.wait(), name="shutdown-waiter")
    try:
        done, _ = await asyncio.wait({consume_task, health_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        if consume_task in done and not stop.is_set():
            exc = consume_task.exception()
            if exc:
                raise exc
            raise RuntimeError("market-data consumer stopped unexpectedly")
        if health_task in done and not stop.is_set():
            exc = health_task.exception()
            if exc:
                raise exc
            raise RuntimeError("health monitor stopped unexpectedly")
    finally:
        stop.set()
        await feed.stop()
        for task in (consume_task, health_task, stop_task):
            task.cancel()
        await asyncio.gather(consume_task, health_task, stop_task, return_exceptions=True)
        close_messages = service.shutdown_close_positions()
        for message in close_messages:
            log.info("%s", message)
            notifier.send("📊 " + message)
        equity = broker.mark_to_market_equity(service.books)
        store.save_equity(broker.balance, equity, len(broker.positions))
        store.event("INFO", "SESSION_STOP", f"balance={broker.balance};equity={equity};closed={service.closed};open={len(broker.positions)}")
        store.finish(broker.balance, equity, f"opened={service.opened};closed={service.closed};open_positions={len(broker.positions)}")
        notifier.send(
            f"🛑 TopAI Scalper v21.0.0 остановлен (PAPER)\nБаланс: {broker.balance:.2f} USDT\n"
            f"Equity: {equity:.2f} USDT\nЗакрыто сделок: {service.closed}"
        )
        await notifier.close()
        store.close()
        log.info("Stopped; paper balance=%s equity=%s db=%s", broker.balance, equity, settings.db_path)


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
