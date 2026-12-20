"""LULD halt bands (Limit Up-Limit Down). Confirmed with the trader 2026-12-16.

Regular hours (9:30-16:00 ET), per the LULD Plan (Amendment 18 doubling rules):
- Percentage chosen by the PREVIOUS day's close, fixed for the day:
    Tier 1 (S&P 500 / Russell 1000 / Tier 1 ETPs): >$3.00: 5%, $0.75-$3.00: 20%, <$0.75: lesser of $0.15 or 75%
    Tier 2 (everything else):                     >$3.00: 10%, $0.75-$3.00: 20%, <$0.75: lesser of $0.15 or 75%
- Doubled 15:35-16:00, except Tier 2 above $3.00. No doubling at the open.
- Reference price: mean of trades over the last 5 minutes; it only moves when the new mean is >= 1% away,
  and a reference stands for at least 30 s. The first reference of the day is the opening price (the app
  uses the first regular-hours trade); before the open the bands are shown from the prior close.
- Trades cannot print outside the bands. Limit state: the best bid sits at the upper band, or the best
  offer at the lower band. If it lasts 15 s the primary listing exchange pauses trading for 5 minutes and
  reopens with an auction. The broker's halt status (IBKR tick 49) is what the app trusts in Paper.
- Bands = reference +/- percentage, rounded to the cent.
- Limit state at a band for 15 s -> 5-minute pause.

Overnight (21:00-04:00 ET, LULD overnight amendment, expected from 2026-12-06):
- 20% below the lower and above the higher of (official close, last round-lot sale at 19:45), with a
  minimum distance of $1.00 (close < $1) or $3.00 (close >= $1).

Pre-market and 16:00-21:00: no LULD bands.

These are computed by the app from trades, not read from the exchange. [VERIFY against official band
messages if IBKR provides them.]
"""
from __future__ import annotations

import datetime as dt
from collections import deque
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from .models import ZERO, D, Side

CENT = Decimal("0.01")


def _r(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Bands:
    lower: Decimal
    upper: Decimal
    reference: Decimal
    pct_label: str                  # e.g. "10%", "20% x2", "$0.15"
    kind: str                       # "regular" | "overnight"

    def contains_stop(self, side: Side, stop: Decimal) -> bool:
        """A stop is usable only if it sits strictly inside the band on its own side."""
        return stop > self.lower if side is Side.LONG else stop < self.upper


def regular_width(prev_close: Decimal, ref: Decimal, tier1: bool, doubled_window: bool, cfg) -> tuple[Decimal, str]:
    """Distance from the reference price to each band during regular hours."""
    h = cfg.halts
    pc = D(prev_close)
    if pc > D(h.tier_price_high):
        pct = D(h.tier1_pct_above_3 if tier1 else h.tier2_pct_above_3)
        double = doubled_window and tier1
        width = ref * pct * (2 if double else 1)
        return width, f"{pct * 100:.0f}%" + (" x2" if double else "")
    if pc >= D(h.tier_price_low):
        pct = D(h.pct_075_to_3)
        width = ref * pct * (2 if doubled_window else 1)
        return width, f"{pct * 100:.0f}%" + (" x2" if doubled_window else "")
    width = min(D(h.sub_075_dollars), ref * D(h.sub_075_pct)) * (2 if doubled_window else 1)
    return width, f"${width:.2f}"


class LuldTracker:
    """Per-ticker running reference price and bands."""

    def __init__(self, symbol: str, cfg, tier1: bool = False):
        self.symbol = symbol
        self.cfg = cfg
        self.tier1 = tier1
        self.prev_close: Decimal | None = None
        self.ref: Decimal | None = None
        self.window: deque = deque()     # (ts, price)
        self.window_sum = ZERO
        self.ref_ts = 0.0
        self.day: dt.date | None = None
        self.overnight_ref_consolidated: Decimal | None = None
        self.last_regular_close: Decimal | None = None    # last 9:30-16:00 trade (stand-in for the official close)

    def set_prev_close(self, pc) -> None:
        self.prev_close = D(pc) if pc is not None else None

    def on_trade(self, ts: float, et: dt.datetime, price: Decimal) -> None:
        if self.day != et.date():
            self.day = et.date()
            self.ref = None
            self.window.clear()
            self.window_sum = ZERO
        t = et.time()
        if dt.time(19, 45) >= t >= dt.time(16, 0):
            self.overnight_ref_consolidated = price       # last sale up to 19:45 for overnight bands
        if not (dt.time(9, 30) <= t < dt.time(16, 0)):
            return
        self.last_regular_close = price
        secs = int(self.cfg.halts.reference_window_s)
        self.window.append((ts, price))
        self.window_sum += price
        while self.window and self.window[0][0] < ts - secs:
            self.window_sum -= self.window.popleft()[1]
        mean = self.window_sum / len(self.window)
        if self.ref is None:
            self.ref, self.ref_ts = price, ts                  # opening price
            return
        hold = float(self.cfg.halts.get("reference_min_hold_s", 30))
        if ts - self.ref_ts >= hold and abs(mean - self.ref) / self.ref >= D(self.cfg.halts.reference_move_pct):
            self.ref, self.ref_ts = mean, ts

    def reopen(self, ts: float, price: Decimal) -> None:
        """After a trading pause the bands restart from the reopening price."""
        self.window.clear()
        self.window.append((ts, D(price)))
        self.window_sum = D(price)
        self.ref, self.ref_ts = D(price), ts

    def bands(self, et: dt.datetime) -> Bands | None:
        if self.prev_close is None:
            return None
        t = et.time()
        if dt.time(9, 30) <= t < dt.time(16, 0):
            ref = self.ref or self.prev_close
            doubled = t >= dt.time(15, 35)
            width, label = regular_width(self.prev_close, ref, self.tier1, doubled, self.cfg)
            return Bands(_r(max(CENT, ref - width)), _r(ref + width), ref, label, "regular")
        if t >= dt.time(21, 0) or t < dt.time(4, 0):
            close = self.last_regular_close or self.prev_close
            cons = self.overnight_ref_consolidated or close
            lo_ref, hi_ref = min(close, cons), max(close, cons)
            pct = D(self.cfg.halts.overnight_pct)
            min_w = D(self.cfg.halts.overnight_min_under_1) if close < 1 else D(self.cfg.halts.overnight_min)
            lower = lo_ref - max(lo_ref * pct, min_w)
            upper = hi_ref + max(hi_ref * pct, min_w)
            return Bands(_r(max(CENT, lower)), _r(upper), close, f"{pct * 100:.0f}% overnight", "overnight")
        return None

    def tight_band(self) -> bool:
        """Closed above $3.00: the tighter 10% (Tier 2) / 5% (Tier 1) band applies today."""
        return self.prev_close is not None and self.prev_close > D(self.cfg.halts.tier_price_high)


def band_risk(side: Side, price: Decimal, stop: Decimal, r: Decimal | None, bands: Bands | None,
              gap_pct: Decimal) -> dict | None:
    """How the LULD bands bear on a trade (trader request 2026-12-19).

    - loss side band (long: lower, short: upper): its distance from price in $, % and R. If it sits between
      price and the stop, a halt can trigger there before the stop does, and the stock can reopen past the stop.
      The gap loss is estimated with `gap_pct` beyond the band [PLACEHOLDER until halt reopen gaps are measured].
    - profit side band: where a halt would pause a winning trade (target beyond it can't fill until it reopens)."""
    if bands is None or price is None or stop is None:
        return None
    loss_edge = bands.lower if side is Side.LONG else bands.upper
    gain_edge = bands.upper if side is Side.LONG else bands.lower
    dist = abs(price - loss_edge)
    rr = r if r else abs(price - stop)
    beyond = stop <= loss_edge if side is Side.LONG else stop >= loss_edge
    out = {"loss_band": float(loss_edge), "loss_band_dist": float(dist),
           "loss_band_pct": float(dist / price) if price else None,
           "loss_band_r": float(dist / rr) if rr else None,
           "gain_band": float(gain_edge), "gain_band_r": float(abs(gain_edge - price) / rr) if rr else None,
           "stop_beyond_band": bool(beyond), "kind": bands.kind, "gap_pct": float(gap_pct)}
    if beyond and rr:
        reopen = loss_edge * (1 - gap_pct) if side is Side.LONG else loss_edge * (1 + gap_pct)
        out["gap_loss_r"] = float(abs(price - reopen) / rr)
        out["gap_reopen"] = float(reopen)
    if bands.kind == "overnight":
        out["note"] = "overnight bands limit prices; there is no automatic pause"
    return out
