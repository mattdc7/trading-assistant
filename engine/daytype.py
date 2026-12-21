"""Day-type setups and the day's price story (trader request 2026-12-21).

Setups (the trader's list):
- FGD  first green day: closes up after one or more red days (long)
- SGD  second green day: a second green close in a row after a red day (long)
- OEGD overextended gap down: opens far below yesterday's close, anticipates the bounce (long)
- OEGU overextended gap up: opens far above yesterday's close after a run, anticipates the short (short)
- GnC  gap and crap: gaps up, then sells off below the open (short, fade)
- FRD  first red day: a red close after one or more green days (short)

Thresholds are in config `setups` and can be changed. During the day "green" and "red" use the last price,
so FGD/SGD/FRD are provisional until 16:00 (`final` says which).
"""
from __future__ import annotations

from .sessions import Session

LONG_SETUPS = ("FGD", "SGD", "OEGD")
SHORT_SETUPS = ("OEGU", "GnC", "FRD")

DEFAULTS = {"oegu_gap_pct": 0.30, "oegu_gap_alone_pct": 0.75, "oegd_gap_pct": 0.20,
            "gnc_gap_pct": 0.15, "gnc_fade_pct": 0.05}


def _f(x):
    return None if x is None else float(x)


def day_stats(bars, clock, prev_close=None) -> dict:
    """The day in time order from 1-min bars (objects with t, o, h, l, c, v or dicts with time/open/...).

    prev close -> PM high -> open -> HOD (time) -> low after HOD -> LOD -> regular close -> AH high/low -> last,
    with the percentages the trader tracks."""
    def get(b, k):
        return getattr(b, k[0]) if hasattr(b, k[0]) else b[k]
    keys = {"t": "time", "o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"}
    rows = []
    for b in bars:
        r = {}
        for k, name in keys.items():
            r[k] = get(b, (k, name)) if hasattr(b, k) else b.get(name)
        rows.append(r)
    rows.sort(key=lambda r: r["t"])
    s: dict = {"pm_high": None, "pm_high_time": None, "pm_low": None, "open": None, "hod": None, "hod_time": None,
               "low_after_hod": None, "lod": None, "close": None, "ah_high": None, "ah_low": None, "last": None,
               "vol_pm": 0, "vol_reg": 0, "vol_ah": 0}
    reg = []
    for r in rows:
        sess = clock.session(r["t"])
        h, l, c, v = float(r["h"]), float(r["l"]), float(r["c"]), int(r["v"] or 0)
        if sess is Session.PRE:
            if s["pm_high"] is None or h > s["pm_high"]:
                s["pm_high"], s["pm_high_time"] = h, r["t"]
            s["pm_low"] = l if s["pm_low"] is None else min(s["pm_low"], l)
            s["vol_pm"] += v
        elif sess is Session.REGULAR:
            if s["open"] is None:
                s["open"] = float(r["o"])
            reg.append(r)
            if s["hod"] is None or h > s["hod"]:
                s["hod"], s["hod_time"] = h, r["t"]
            s["lod"] = l if s["lod"] is None else min(s["lod"], l)
            s["close"] = c
            s["vol_reg"] += v
        elif sess is Session.AFTER:
            s["ah_high"] = h if s["ah_high"] is None else max(s["ah_high"], h)
            s["ah_low"] = l if s["ah_low"] is None else min(s["ah_low"], l)
            s["vol_ah"] += v
        s["last"] = c
    if s["hod_time"] is not None:
        after = [float(r["l"]) for r in reg if r["t"] >= s["hod_time"]]
        s["low_after_hod"] = min(after) if after else None
    pc = _f(prev_close)
    s["prev_close"] = pc
    pct = lambda a, b: None if a is None or not b else round(a / b - 1, 4)
    s.update({
        "pct_pm_high": pct(s["pm_high"], pc),            # % up at the PM high
        "pct_open": pct(s["open"], pc),                  # % up at the open (the gap)
        "pct_hod": pct(s["hod"], pc),                    # % up at HOD
        "pct_open_to_hod": pct(s["hod"], s["open"]),     # run from the open to HOD
        "pct_low_from_hod": pct(s["low_after_hod"], s["hod"]),   # % down at the lowest price after HOD
        "pct_lod": pct(s["lod"], pc),
        "pct_close": pct(s["close"], pc),                # % up at the close
        "pct_close_from_high": pct(s["close"], s["hod"]),        # % down from HOD at the close
        "pct_ah_high": pct(s["ah_high"], pc),
        "pct_last": pct(s["last"], pc),
    })
    return s


def classify(daily: list[dict], prev_close, open_, last, cfg=None, *, final: bool = False) -> dict:
    """Setups for today from daily bars before today (oldest first) and today's open and last/close price."""
    c = {**DEFAULTS, **(dict(cfg.get("setups", {})) if cfg is not None else {})}
    closes = [float(b["close"]) for b in daily if b.get("close") is not None]
    pc = _f(prev_close) if prev_close is not None else (closes[-1] if closes else None)
    o, px = _f(open_), _f(last)
    tags: list[str] = []
    if pc is None or px is None:
        return {"tags": tags, "final": final, "green_streak": None, "gap": None}
    # consecutive green closes before today (yesterday, the day before, ...)
    streak = 0
    for i in range(len(closes) - 1, 0, -1):
        if closes[i] > closes[i - 1]:
            streak += 1
        else:
            break
    if not closes:
        streak = None                       # no daily history: green/red-day setups can't be told
    green_today, red_today = px > pc, px < pc
    gap = None if o is None else o / pc - 1
    if green_today and streak == 0 and closes:
        tags.append("FGD")
    if green_today and streak == 1:
        tags.append("SGD")
    if gap is not None and gap <= -float(c["oegd_gap_pct"]):
        tags.append("OEGD")
    if gap is not None and (gap >= float(c["oegu_gap_alone_pct"]) or (gap >= float(c["oegu_gap_pct"]) and (streak or 0) >= 1)):
        tags.append("OEGU")
    if gap is not None and o and gap >= float(c["gnc_gap_pct"]) and px <= o * (1 - float(c["gnc_fade_pct"])):
        tags.append("GnC")
    if red_today and (streak or 0) >= 1:
        tags.append("FRD")
    return {"tags": tags, "final": final, "green_streak": streak, "gap": None if gap is None else round(gap, 4)}


def for_side(tags: list[str], side: str | None) -> list[str]:
    """The setups that fit a trade's direction (all of them when the side is unknown)."""
    if side == "long":
        return [t for t in tags if t in LONG_SETUPS]
    if side == "short":
        return [t for t in tags if t in SHORT_SETUPS]
    return list(tags)
