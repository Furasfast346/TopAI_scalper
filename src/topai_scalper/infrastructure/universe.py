from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import aiohttp

from topai_scalper.domain.instruments import InstrumentRules

log = logging.getLogger(__name__)
API = "https://api.bybit.com"
CORE_DEFAULT = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
# Used only if the public discovery endpoints are temporarily unavailable.
# The normal path validates current status and ranks by live 24h turnover.
FALLBACK_EXTRAS = (
    "XRPUSDT", "BNBUSDT", "DOGEUSDT", "ADAUSDT", "LINKUSDT",
    "AVAXUSDT", "TONUSDT", "DOTUSDT", "LTCUSDT", "BCHUSDT",
    "TRXUSDT", "SUIUSDT", "APTUSDT", "NEARUSDT", "ARBUSDT",
    "OPUSDT", "INJUSDT", "UNIUSDT", "ATOMUSDT", "FILUSDT",
)
_STABLE_BASES = {
    "USDT", "USDC", "USDE", "DAI", "TUSD", "FDUSD", "USDD", "USD1",
    "USDP", "EUR", "EURI", "PYUSD", "USTC",
}


@dataclass(frozen=True, slots=True)
class UniverseRow:
    symbol: str
    turnover_24h: float
    spread_bps: float


@dataclass(frozen=True, slots=True)
class UniverseSelection:
    symbols: tuple[str, ...]
    rows: tuple[UniverseRow, ...]
    source: str


def parse_instrument_rules(rows: list[dict], symbols: tuple[str, ...]) -> dict[str, InstrumentRules]:
    """Parse Bybit V5 public lot/price filters for the requested instruments."""
    requested = set(symbols)
    rules: dict[str, InstrumentRules] = {}
    for row in rows:
        symbol = str(row.get("symbol", "")).upper()
        if symbol not in requested:
            continue
        lot = row.get("lotSizeFilter") or {}
        price = row.get("priceFilter") or {}
        try:
            # Linear/inverse use qtyStep/minOrderQty/minNotionalValue. Spot uses
            # basePrecision/minOrderAmt and does not support pagination.
            step_raw = lot.get("qtyStep") or lot.get("basePrecision")
            if not step_raw:
                continue
            step = Decimal(str(step_raw))
            min_qty = Decimal(str(lot.get("minOrderQty") or "0"))
            min_notional = Decimal(str(lot.get("minNotionalValue") or lot.get("minOrderAmt") or "0"))
            max_market = Decimal(str(lot.get("maxMktOrderQty") or lot.get("maxMarketOrderQty") or "0"))
            max_limit = Decimal(str(lot.get("maxOrderQty") or lot.get("maxLimitOrderQty") or "0"))
            tick_size = Decimal(str(price.get("tickSize") or "0"))
            if (step <= 0 or min_qty < 0 or min_notional < 0 or max_market < 0
                    or max_limit < 0 or tick_size < 0):
                continue
        except (InvalidOperation, ValueError, TypeError):
            continue
        rules[symbol] = InstrumentRules(
            symbol=symbol, qty_step=step, min_order_qty=min_qty,
            min_notional=min_notional, max_market_order_qty=max_market,
            max_limit_order_qty=max_limit, tick_size=tick_size,
        )
    return rules


async def fetch_instrument_rules(
    symbols: tuple[str, ...], category: str = "linear", timeout_s: float = 10.0,
) -> dict[str, InstrumentRules]:
    """Load current public instrument filters. No authentication is used."""
    if not symbols:
        return {}
    if category not in {"linear", "inverse", "spot"}:
        return {}
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    rows: list[dict] = []
    async with aiohttp.ClientSession(timeout=timeout) as session:
        if category == "spot":
            payload = await BybitUniverseDiscovery._get(
                session, "/v5/market/instruments-info", {"category": "spot"},
            )
            rows.extend(payload.get("result", {}).get("list", []))
        else:
            cursor = ""
            for _ in range(20):
                params = {"category": category, "status": "Trading", "limit": 1000}
                if cursor:
                    params["cursor"] = cursor
                payload = await BybitUniverseDiscovery._get(
                    session, "/v5/market/instruments-info", params,
                )
                page = payload.get("result", {})
                rows.extend(page.get("list", []))
                cursor = str(page.get("nextPageCursor") or "")
                if not cursor:
                    break
    return parse_instrument_rules(rows, symbols)


class BybitUniverseDiscovery:
    """Discovers active USDT linear perpetuals using Bybit public REST only."""

    def __init__(self, extra_count: int = 20, min_turnover: float = 5_000_000.0,
                 max_spread_bps: float = 25.0, timeout_s: float = 10.0):
        self.extra_count = extra_count
        self.min_turnover = min_turnover
        self.max_spread_bps = max_spread_bps
        self.timeout_s = timeout_s

    @staticmethod
    def _is_crypto_usdt_perpetual(symbol: str, instrument: dict, excluded: set[str]) -> bool:
        base = str(instrument.get("baseCoin", "")).upper()
        # Bybit exposes a region/symbolType field for some TradFi instruments.
        # Crypto perps normally have it empty; exclude non-empty values so that
        # stock/TradFi contracts do not silently enter a crypto-only universe.
        return (
            symbol not in excluded
            and instrument.get("status") == "Trading"
            and instrument.get("contractType") == "LinearPerpetual"
            and instrument.get("quoteCoin") == "USDT"
            and instrument.get("settleCoin") == "USDT"
            and not str(instrument.get("symbolType", "") or "").strip()
            and base not in _STABLE_BASES
            and not base.endswith(("2L", "2S", "3L", "3S"))
        )

    async def discover(self, exclude: tuple[str, ...] = ()) -> UniverseSelection:
        if self.extra_count <= 0:
            return UniverseSelection((), (), "disabled")
        timeout = aiohttp.ClientTimeout(total=self.timeout_s)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            instruments = await self._instruments(session)
            tickers = await self._tickers(session)

        candidates: list[UniverseRow] = []
        excluded = set(exclude) | set(CORE_DEFAULT)
        for symbol, instrument in instruments.items():
            if symbol in excluded:
                continue
            if not self._is_crypto_usdt_perpetual(symbol, instrument, excluded):
                continue
            ticker = tickers.get(symbol)
            if not ticker:
                continue
            try:
                turnover = float(Decimal(str(ticker.get("turnover24h", "0"))))
                bid = Decimal(str(ticker.get("bid1Price", "0")))
                ask = Decimal(str(ticker.get("ask1Price", "0")))
                if turnover <= 0 or bid <= 0 or ask <= bid:
                    continue
                mid = (bid + ask) / Decimal("2")
                spread = float((ask - bid) / mid * Decimal("10000"))
            except (InvalidOperation, ValueError, ZeroDivisionError):
                continue
            if turnover >= self.min_turnover and spread <= self.max_spread_bps:
                candidates.append(UniverseRow(symbol, turnover, spread))

        candidates.sort(key=lambda row: row.turnover_24h, reverse=True)
        selected = candidates[:self.extra_count]
        # Relax only the turnover screen if fewer than requested survive; retain
        # the explicit spread ceiling and trading-status checks.
        if len(selected) < self.extra_count:
            selected_set = {row.symbol for row in selected}
            relaxed: list[UniverseRow] = []
            for symbol, instrument in instruments.items():
                if symbol in excluded or symbol in selected_set:
                    continue
                if not self._is_crypto_usdt_perpetual(symbol, instrument, excluded):
                    continue
                ticker = tickers.get(symbol)
                if not ticker:
                    continue
                try:
                    turnover = float(Decimal(str(ticker.get("turnover24h", "0"))))
                    bid = Decimal(str(ticker.get("bid1Price", "0")))
                    ask = Decimal(str(ticker.get("ask1Price", "0")))
                    if turnover <= 0 or bid <= 0 or ask <= bid:
                        continue
                    mid = (bid + ask) / Decimal("2")
                    spread = float((ask - bid) / mid * Decimal("10000"))
                except (InvalidOperation, ValueError, ZeroDivisionError):
                    continue
                if turnover > 0 and spread <= self.max_spread_bps:
                    relaxed.append(UniverseRow(symbol, turnover, spread))
            relaxed.sort(key=lambda row: row.turnover_24h, reverse=True)
            selected.extend(relaxed[:self.extra_count - len(selected)])

        selected = selected[:self.extra_count]
        if not selected:
            raise RuntimeError("Bybit discovery returned no eligible USDT perpetual symbols")
        return UniverseSelection(tuple(row.symbol for row in selected), tuple(selected), "bybit_dynamic")

    async def _instruments(self, session: aiohttp.ClientSession) -> dict[str, dict]:
        result: dict[str, dict] = {}
        cursor = ""
        # Bybit currently allows up to 1000 rows per page; retain cursor pagination.
        for _ in range(20):
            params = {"category": "linear", "status": "Trading", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            payload = await self._get(session, "/v5/market/instruments-info", params)
            page = payload.get("result", {})
            for item in page.get("list", []):
                symbol = str(item.get("symbol", "")).upper()
                if symbol:
                    result[symbol] = item
            cursor = str(page.get("nextPageCursor") or "")
            if not cursor:
                break
        return result

    async def _tickers(self, session: aiohttp.ClientSession) -> dict[str, dict]:
        payload = await self._get(session, "/v5/market/tickers", {"category": "linear"})
        return {str(row.get("symbol", "")).upper(): row for row in payload.get("result", {}).get("list", [])}

    @staticmethod
    async def _get(session: aiohttp.ClientSession, path: str, params: dict) -> dict:
        async with session.get(API + path, params=params) as response:
            response.raise_for_status()
            payload = await response.json()
        if payload.get("retCode") != 0:
            raise RuntimeError(f"Bybit REST {path} retCode={payload.get('retCode')} retMsg={payload.get('retMsg')}")
        return payload

    def fallback(self, exclude: tuple[str, ...] = ()) -> UniverseSelection:
        extras = tuple(s for s in FALLBACK_EXTRAS if s not in set(exclude))[:self.extra_count]
        return UniverseSelection(extras, (), "static_fallback")
