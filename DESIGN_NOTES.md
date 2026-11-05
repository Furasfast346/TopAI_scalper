# V21 design notes

V21 is a PAPER-only directional microstructure scalper. It combines event-level OFI, microprice displacement/change, depth imbalance, aggressive trade flow and an absorption proxy. The composite score is directional conviction, not a calibrated probability.

Directional entries at local range edges require a causally observed impulse, pullback and reclaim. The strategy uses a per-symbol ring buffer based on monotonic receive time in live operation. The exchange timestamp is a replay fallback only.

Candidates still pass spread, freshness, liquidity, exact-size L2 VWAP, fees, slippage, portfolio exposure, cooldown and daily loss gates. A volatility budget is a screening proxy; it is not a forecast. A candidate rejected for taker economics can be retained for post-only shadow research, which is not an actual limit-order fill simulator.

Feature snapshots are written at the configured interval. Full feature JSON is stored once in `market_observations`; `trade_decisions` holds a compact decision row to avoid duplicating payloads. Raw public trades are bounded by `MAX_RAW_TRADES`.

V21 is a new hypothesis, not a proven profitable system. The supplied V20 sample is a single PAPER session and sparse snapshot replay; it cannot establish positive out-of-sample expectancy.
