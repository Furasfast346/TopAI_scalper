from __future__ import annotations
from dataclasses import dataclass, field
from decimal import Decimal
from time import monotonic
from typing import Literal

D = Decimal
AggressorSide = Literal["Buy", "Sell"]

@dataclass(slots=True, frozen=True)
class TradePrint:
    symbol: str
    side: AggressorSide
    price: Decimal
    qty: Decimal
    timestamp_ms: int
    trade_id: str = ""
    # Local monotonic receive time; zero means legacy/offline exchange-time fixture.
    # Live strategy features use this clock to align independently delivered topics.
    received_monotonic_ms: int = 0

    @property
    def notional(self) -> Decimal:
        return self.price * self.qty

@dataclass(slots=True)
class OrderBook:
    symbol: str
    bids: dict[Decimal, Decimal] = field(default_factory=dict)
    asks: dict[Decimal, Decimal] = field(default_factory=dict)
    update_id: int | None = None
    sequence: int | None = None
    exchange_ts_ms: int | None = None
    received_at: float = 0.0
    valid: bool = False

    @property
    def best_bid(self) -> Decimal | None:
        return max(self.bids) if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return min(self.asks) if self.asks else None

    @property
    def mid(self) -> Decimal | None:
        bid, ask = self.best_bid, self.best_ask
        return (bid + ask) / D("2") if bid is not None and ask is not None and bid < ask else None

    @property
    def spread_bps(self) -> float | None:
        mid, bid, ask = self.mid, self.best_bid, self.best_ask
        if mid is None or bid is None or ask is None:
            return None
        return float((ask - bid) / mid * D("10000"))

    def is_fresh(self, max_age_s: float, now: float | None = None) -> bool:
        current = monotonic() if now is None else now
        return self.valid and self.received_at > 0 and current - self.received_at <= max_age_s

    def top_levels(self, side: str, depth: int = 5) -> list[tuple[Decimal, Decimal]]:
        source = self.bids if side == "bid" else self.asks
        return sorted(source.items(), key=lambda x: x[0], reverse=(side == "bid"))[:depth]
