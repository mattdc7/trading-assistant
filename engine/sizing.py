"""Sizing and entry checks (SPEC §4, §5.1, §5.1a).

`plan_entry` is pure: it reads the quote, levels and the risk client, and returns an EntryPreview
(the preview HUD recomputes it on every quote) or a Rejection with the reason.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from .models import ZERO, D, EntryPreview, Quote, Rejection, Side


def entry_cap(side: Side, q: Quote, cfg) -> Decimal:
    m = D(cfg.sizing.entry_cap_spread_mult)
    return q.ask + m * q.spread if side is Side.LONG else q.bid - m * q.spread


def min_stop_distance(q: Quote, cfg) -> Decimal:
    return max(D(cfg.sizing.min_stop_distance), D(cfg.sizing.min_stop_spread_mult) * q.spread)


def cushion(q: Quote, cfg) -> Decimal:
    """How far beyond a level a stop goes: the spread, never under the configured minimum."""
    return max(q.spread, D(cfg.sizing.get("level_cushion_min", "0.02")))


def cushioned(level: Decimal, price: Decimal, q: Quote, cfg) -> Decimal:
    """A level below price (a long's stop) moves down by the cushion; above price (a short's) moves up."""
    level = D(level)
    return level - cushion(q, cfg) if level < price else level + cushion(q, cfg)


def touch(side: Side, q: Quote) -> Decimal:
    """The price an entry on this side trades against: ask for a long, bid for a short."""
    return q.ask if side is Side.LONG else q.bid


def resolve_risk_level(side: Side, q: Quote, trader_level: Decimal | None,
                       ref_high: Decimal | None, ref_low: Decimal | None, cfg):
    """SPEC §5.1a. Returns (level, auto_used) or a Rejection."""
    pct = D(cfg.sizing.auto_stop_near_extreme_pct)
    price = touch(side, q)
    auto = None
    md = min_stop_distance(q, cfg)
    if side is Side.SHORT and ref_high:
        if price <= ref_high and (ref_high - price) / ref_high <= pct:
            auto = max(ref_high + cushion(q, cfg), price + md)     # at a fresh high: still a usable stop
    if side is Side.LONG and ref_low:
        if price >= ref_low and (price - ref_low) / ref_low <= pct:
            auto = min(ref_low - cushion(q, cfg), price - md)
    if trader_level is None:
        if auto is None:
            return Rejection("no risk level set, and price is not near the reference high/low")
        return auto, True
    # Trader 2026-12-18: the auto level is only a starting point; a level the trader set or dragged wins.
    return D(trader_level), False


# 2.5R: about where costs leave a ~40% win rate at break-even on a $2 risk (trader request 2026-12-25)
R_MULTIPLES = (1, 2, Decimal("2.5"), 3)


def r_lines(side: Side, entry: Decimal, level: Decimal) -> dict:
    r = abs(entry - level)
    return {f"{k}R": entry + side.sign * k * r for k in R_MULTIPLES}


def plan_entry(*, cfg, symbol: str, side: Side, big: bool, quote: Quote | None,
               trader_level: Decimal | None, ref_high: Decimal | None, ref_low: Decimal | None,
               risk, today: dt.date, buying_power: Decimal | None,
               entry_pending: bool = False, guard_blocked: str | None = None,
               shortable_shares: int | None = None, connected: bool = True, add_to=None, halt_bands=None):
    """add_to: (stop, held, avg) of the open position when the entry key adds to it.

    An add uses the position's current stop as its risk level and is capped so that the total loss if
    that stop is hit (shares held plus shares added) stays within the trade's risk amount."""
    if not connected:
        return Rejection("broker not connected/reconciled: entries blocked")
    if guard_blocked:
        return Rejection(f"entries blocked on {symbol}: {guard_blocked}")
    if entry_pending:
        return Rejection("an entry is already pending on this ticker")
    if quote is None or quote.bid <= 0 or quote.ask <= 0 or quote.ask < quote.bid:
        return Rejection("no valid quote")
    risk_cap = None
    if add_to is not None:
        stop, held, avg = (D(add_to[0]), int(add_to[1]), D(add_to[2]))
        level, auto = stop, False
        used = held * max(ZERO, side.sign * (avg - stop))         # loss on the shares held if the stop is hit
        trade_risk = risk.limits().big_risk if big else risk.limits().normal_risk
        risk_cap = trade_risk - used
        if risk_cap <= 0:
            return Rejection(f"position is already sized for its stop: {held} shares risk ${used:.2f} "
                             f"of the ${trade_risk} trade risk")
    else:
        lv = resolve_risk_level(side, quote, trader_level, ref_high, ref_low, cfg)
        if isinstance(lv, Rejection):
            return lv
        level, auto = lv
    price = touch(side, quote)
    # The level's side decides the direction; the key pressed must match it.
    if side is Side.LONG and not level < price:
        return Rejection("stop is above price: can't add to a long here" if add_to is not None
                         else "risk level is above price: that is a short, not a long")
    if side is Side.SHORT and not level > price:
        return Rejection("stop is below price: can't add to a short here" if add_to is not None
                         else "risk level is below price: that is a long, not a short")
    halt_warning = None
    if halt_bands is not None and not halt_bands.contains_stop(side, level):
        # trader's rule 2026-12-16: warn only, never block
        edge = halt_bands.lower if side is Side.LONG else halt_bands.upper
        halt_warning = (f"HALT RISK: {'lower' if side is Side.LONG else 'upper'} band {edge} "
                        f"({halt_bands.pct_label}) is inside the stop {level}")
    if abs(price - level) < min_stop_distance(quote, cfg):
        return Rejection(f"stop distance {abs(price - level)} is under the minimum {min_stop_distance(quote, cfg)}")
    cap = entry_cap(side, quote, cfg)
    per_share = abs(cap - level)
    r = risk.check_entry(symbol, per_share, big, today, risk_cap) if risk_cap is not None else \
        risk.check_entry(symbol, per_share, big, today)
    if isinstance(r, Rejection):
        if add_to is not None and "below 1" in r.reason:
            return Rejection(f"room left in the trade risk (${risk_cap:.2f}) is less than 1 share at this stop")
        return r
    shares, reduced, risk_dollars = r
    if side is Side.SHORT:
        if shortable_shares is None or shortable_shares <= 0:
            return Rejection("no borrow available")
        if shortable_shares < shares:
            return Rejection(f"shortable shares {shortable_shares} below order size {shares}")
    if buying_power is None:
        return Rejection("broker buying power unknown")
    if cap * shares > D(buying_power):
        return Rejection("order cost exceeds the buying power the broker reports")
    p = EntryPreview(side=side, risk_level=level, cap=cap, shares=shares, risk_dollars=risk_dollars,
                     per_share=per_share, size_reduced=reduced, auto_level=auto,
                     r_lines=r_lines(side, price, level))
    if halt_warning:
        p.warnings.append(halt_warning)
    elif halt_bands is not None:
        p.warnings.append(f"halt band {halt_bands.lower}-{halt_bands.upper} ({halt_bands.pct_label})")
    if reduced:
        p.warnings.append("size reduced")
    return p
