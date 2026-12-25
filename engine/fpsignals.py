"""Footprint entry signals (trader request 2026-12-25): read the buying and selling at each price inside a bar,
so a possible entry can be flagged on the chart without zooming in on the footprint.

Four signals, each in both directions, and only where price is at a level that matters (high or low of the day,
VWAP, or a break of the last 20 bars):

* absorption       heavy buying at the ask in the top quarter of a bar near the high of day, yet the bar closes in
                   its lower half: a seller is soaking up the buyers (short). Mirror at the low (long).
* stacked imbalance three or more prices in a row where buyers outnumber sellers about 3 to 1 (ask volume at a
                   price vs bid volume one price below), in a bar that closes up (long). Mirror for sellers (short).
* delta divergence a new 20-bar high made with less than half the net buying (delta) of the previous high (short);
                   a new low made on less than half the net selling of the previous low (long).
* trapped traders  a bar makes a new high with heavy buying in its top quarter, and the next bar closes back below
                   that buying: those buyers are now losing (short). Mirror at a new low (long).

The numbers are starting points. Nothing here assumes a signal works: each one is recorded with its outcome in
the pattern book (engine/patterns.py), and the app shows its odds only from those records, "not enough data"
until 30 examples over 10 ticker-days. These are guidance only: they never place or block an order.
"""
from __future__ import annotations

FP_PATTERNS = {
    "fp_absorb_bull": ("Absorption at the low (sellers absorbed)", 1, "Abs"),
    "fp_absorb_bear": ("Absorption at the high (buyers absorbed)", -1, "Abs"),
    "fp_stack_bull": ("Stacked buy imbalances", 1, "Stk"),
    "fp_stack_bear": ("Stacked sell imbalances", -1, "Stk"),
    "fp_div_bull": ("New low on weaker selling (delta divergence)", 1, "Δdv"),
    "fp_div_bear": ("New high on weaker buying (delta divergence)", -1, "Δdv"),
    "fp_trap_bull": ("Trapped sellers at a new low", 1, "Trap"),
    "fp_trap_bear": ("Trapped buyers at a new high", -1, "Trap"),
}

LOOK = 20               # bars back for "new high / new low"
ZONE = 0.25             # top / bottom quarter of the bar
RATIO = 3.0             # imbalance ratio
STACK = 3               # prices in a row


def _tot(cells: dict) -> tuple[float, float]:
    return sum(v[0] for v in cells.values()), sum(v[1] for v in cells.values())


def _zone(cells: dict, lo: float, hi: float) -> tuple[float, float, float, float]:
    """(bought, sold, lowest price, highest price) for prices in [lo, hi]."""
    ps = [p for p in cells if lo - 1e-9 <= p <= hi + 1e-9]
    if not ps:
        return 0.0, 0.0, 0.0, 0.0
    return sum(cells[p][0] for p in ps), sum(cells[p][1] for p in ps), min(ps), max(ps)


def _stack(cells: dict, buy: bool, min_vol: float) -> tuple[float, float] | None:
    """Lowest and highest price of the first run of STACK diagonal imbalances, or None."""
    ps = sorted(cells)
    run: list[float] = []
    for k in range(1, len(ps)):
        if buy:
            a, b = cells[ps[k]][0], cells[ps[k - 1]][1]          # ask at p vs bid one price below
        else:
            a, b = cells[ps[k - 1]][1], cells[ps[k]][0]          # bid at p vs ask one price above
        if a >= min_vol and a >= RATIO * max(b, 1):
            run.append(ps[k] if buy else ps[k - 1])
            if len(run) >= STACK:
                return min(run), max(run)
        else:
            run = []
    return None


def detect(bars, cells: list[dict], a: float, tick: float, hod: float | None, lod: float | None,
           vwap: float | None) -> list[dict]:
    """bars: the timeframe's bars (objects with t, o, h, l, c, v), last one just closed. cells[i]: the footprint of
    bars[i] as {price: [bought, sold, other]} (empty when there was no tick data). Returns
    [{name, dir, reason, stop}] for the last bar."""
    if len(bars) < 3 or len(cells) != len(bars) or not a:
        return []
    b, p = bars[-1], bars[-2]
    cb, cp = cells[-1], cells[-2]
    if not cb:
        return []
    near = lambda x, lvl, k=0.5: lvl is not None and abs(x - lvl) <= k * a   # noqa: E731
    prior = bars[-LOOK - 1:-1]
    prior_hi = max(x.h for x in prior) if prior else None
    prior_lo = min(x.l for x in prior) if prior else None
    rng = b.h - b.l
    vb, sb = _tot(cb)
    v = vb + sb
    out = []
    f = lambda x: f"{x:,.0f}"   # noqa: E731

    if rng > 0 and v > 0:
        # absorption
        tb, ts, _, _ = _zone(cb, b.h - ZONE * rng, b.h)
        if tb + ts >= 0.35 * v and tb >= 2 * max(ts, 1) and b.c <= b.l + 0.5 * rng and \
                (near(b.h, hod) or near(b.h, vwap, 0.3)):
            out.append({"name": "fp_absorb_bear", "dir": -1, "stop": round(b.h + tick, 4),
                        "reason": f"{f(tb)} sh bought at the ask in the top of the bar, but it closed in the lower half"
                                  f" {'at the high of day' if near(b.h, hod) else 'at VWAP'}: a seller absorbing buyers"})
        lb, ls, _, _ = _zone(cb, b.l, b.l + ZONE * rng)
        if lb + ls >= 0.35 * v and ls >= 2 * max(lb, 1) and b.c >= b.l + 0.5 * rng and \
                (near(b.l, lod) or near(b.l, vwap, 0.3)):
            out.append({"name": "fp_absorb_bull", "dir": 1, "stop": round(b.l - tick, 4),
                        "reason": f"{f(ls)} sh sold at the bid in the bottom of the bar, but it closed in the upper half"
                                  f" {'at the low of day' if near(b.l, lod) else 'at VWAP'}: a buyer absorbing sellers"})
        # stacked imbalances
        min_vol = max(100.0, 0.03 * v)
        up = _stack(cb, True, min_vol)
        if up and b.c > b.o and ((prior_hi is not None and b.c > prior_hi) or near(b.l, vwap, 0.3) or near(b.l, lod)):
            out.append({"name": "fp_stack_bull", "dir": 1, "stop": round(up[0] - tick, 4),
                        "reason": f"buyers outnumbered sellers {RATIO:.0f}:1 at {STACK}+ prices in a row "
                                  f"({up[0]:.2f}-{up[1]:.2f}), bar closed up "
                                  f"{'through the 20-bar high' if prior_hi is not None and b.c > prior_hi else 'off support'}"})
        dn = _stack(cb, False, min_vol)
        if dn and b.c < b.o and ((prior_lo is not None and b.c < prior_lo) or near(b.h, vwap, 0.3) or near(b.h, hod)):
            out.append({"name": "fp_stack_bear", "dir": -1, "stop": round(dn[1] + tick, 4),
                        "reason": f"sellers outnumbered buyers {RATIO:.0f}:1 at {STACK}+ prices in a row "
                                  f"({dn[0]:.2f}-{dn[1]:.2f}), bar closed down "
                                  f"{'through the 20-bar low' if prior_lo is not None and b.c < prior_lo else 'off resistance'}"})

    # delta divergence against the previous high / low inside the lookback
    if prior and len(prior) >= 5:
        deltas = [(_tot(c)[0] - _tot(c)[1]) if c else None for c in cells[-LOOK - 1:-1]]
        d_now = vb - sb
        if prior_hi is not None and b.h > prior_hi and (near(b.h, hod) or hod is None):
            j = max(range(len(prior)), key=lambda i: prior[i].h)
            dj = deltas[j] if j < len(deltas) else None
            if dj is not None and dj > 0 and d_now < 0.5 * dj:
                out.append({"name": "fp_div_bear", "dir": -1, "stop": round(b.h + tick, 4),
                            "reason": f"new high made with delta {d_now:+,.0f} vs {dj:+,.0f} at the last high: "
                                      "fewer buyers doing the pushing"})
        if prior_lo is not None and b.l < prior_lo and (near(b.l, lod) or lod is None):
            j = min(range(len(prior)), key=lambda i: prior[i].l)
            dj = deltas[j] if j < len(deltas) else None
            if dj is not None and dj < 0 and d_now > 0.5 * dj:
                out.append({"name": "fp_div_bull", "dir": 1, "stop": round(b.l - tick, 4),
                            "reason": f"new low made with delta {d_now:+,.0f} vs {dj:+,.0f} at the last low: "
                                      "fewer sellers doing the pushing"})

    # trapped traders: the previous bar made the new extreme with heavy aggression, this bar reverses through it
    if cp and len(bars) >= 4:
        pp = bars[-LOOK - 2:-2]
        p_rng = p.h - p.l
        vbp, sbp = _tot(cp)
        if pp and p_rng > 0 and vbp + sbp > 0:
            if p.h > max(x.h for x in pp) and (near(p.h, hod) or hod is None):
                tb, ts, zlo, _ = _zone(cp, p.h - ZONE * p_rng, p.h)
                if tb >= 0.3 * (vbp + sbp) and tb >= 2 * max(ts, 1) and b.c < zlo:
                    out.append({"name": "fp_trap_bear", "dir": -1, "stop": round(max(p.h, b.h) + tick, 4),
                                "reason": f"{f(tb)} sh bought at the new high ({zlo:.2f}-{p.h:.2f}), then price closed "
                                          "back below it: those buyers are trapped"})
            if p.l < min(x.l for x in pp) and (near(p.l, lod) or lod is None):
                lb, ls, _, zhi = _zone(cp, p.l, p.l + ZONE * p_rng)
                if ls >= 0.3 * (vbp + sbp) and ls >= 2 * max(lb, 1) and b.c > zhi:
                    out.append({"name": "fp_trap_bull", "dir": 1, "stop": round(min(p.l, b.l) - tick, 4),
                                "reason": f"{f(ls)} sh sold at the new low ({p.l:.2f}-{zhi:.2f}), then price closed "
                                          "back above it: those sellers are trapped"})
    return out
