from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN

D = Decimal


@dataclass(frozen=True, slots=True)
class InstrumentRules:
    """Public venue lot/price filters for a single Bybit instrument."""

    symbol: str
    qty_step: Decimal
    min_order_qty: Decimal = D("0")
    min_notional: Decimal = D("0")
    max_market_order_qty: Decimal = D("0")
    max_limit_order_qty: Decimal = D("0")
    tick_size: Decimal = D("0")

    def round_qty_down(self, qty: Decimal) -> Decimal:
        if qty <= 0 or self.qty_step <= 0:
            return D("0")
        return (qty / self.qty_step).to_integral_value(rounding=ROUND_DOWN) * self.qty_step
