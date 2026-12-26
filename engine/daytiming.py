"""When small-cap movers make their low and high of day (trader request 2026-12-26).

The trader's observation to test: the low of day often comes around 10:00 ET and the high around 11:30, drifting
a little earlier or later from day to day. For every mover (recorded by the app, or found by the intraday scan)
the app keeps the regular-hours 1-minute day and records:

    low of day and its time, high of day and its time (ET), which came first, minutes from the low to the high
    (or from the high to the low on days the high came first: kept apart, so the low-to-high average means
    something)

Statistics show medians with the middle 50% range and the sample size, "not enough data" below `min_days`, and the
drift as minutes per trading day from a straight line through each date's median time. These are after-the-fact
statistics: the low and high of a day are only known once it is over. Movers are chosen because they ran, so the
numbers describe stocks that moved, not small caps in general.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import sqlite3
from pathlib import Path

from .sessions import ET

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS day_timing (day TEXT, symbol TEXT, lod REAL, lod_t INTEGER, hod REAL, hod_t INTEGER,
  low_first INTEGER, minutes INTEGER, open REAL, close REAL, source TEXT, PRIMARY KEY (day, symbol));
CREATE TABLE IF NOT EXISTS swings (day TEXT, symbol TEXT, k INTEGER, dir INTEGER, t0 INTEGER, p0 REAL, t1 INTEGER,
  p1 REAL, PRIMARY KEY (day, symbol, k));
CREATE TABLE IF NOT EXISTS day_bars (day TEXT, symbol TEXT, t INTEGER, o REAL, h REAL, l REAL, c REAL,
  PRIMARY KEY (day, symbol, t));
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
"""
SWING_PCT = 0.05            # a swing counts once price reverses 5% from its last high or low (noise filter)
OPEN_MIN = 9 * 60 + 30


def clock_min(ts: int) -> int:
    """Minutes after midnight ET."""
    d = dt.datetime.fromtimestamp(ts, ET)
    return d.hour * 60 + d.minute


def fmt(m: float | None) -> str | None:
    if m is None:
        return None
    m = int(round(m))
    h, mm = divmod(m, 60)
    return f"{(h - 1) % 12 + 1}:{mm:02d} {'AM' if h < 12 else 'PM'}"


def timing(bars: list[tuple], swing_pct: float = SWING_PCT) -> dict | None:
    """bars: [(t, o, h, l, c), ...] one day's regular-hours 1-minute bars. The first bar at the extreme wins."""
    rth = [b for b in bars if OPEN_MIN <= clock_min(int(b[0])) < 16 * 60]
    if len(rth) < 30:
        return None
    lo = min(rth, key=lambda b: b[3])
    hi = max(rth, key=lambda b: b[2])
    low_first = lo[0] < hi[0]
    after = [b for b in rth if b[0] > hi[0]]
    la = min(after, key=lambda b: b[3]) if after else None
    return {"low_after_hod": None if la is None else la[3], "low_after_hod_t": None if la is None else int(la[0]),
            "swings": swings(rth, swing_pct),
            "lod": lo[3], "lod_t": int(lo[0]), "hod": hi[2], "hod_t": int(hi[0]), "low_first": int(low_first),
            "minutes": int(abs(hi[0] - lo[0]) // 60), "open": rth[0][1], "close": rth[-1][4]}


def swings(bars: list[tuple], pct: float = SWING_PCT) -> list[tuple]:
    """Zig-zag swings: [(dir, t0, p0, t1, p1)], dir 1 = low to high, -1 = high to low. A new swing starts only after
    price reverses `pct` from the running extreme, so small wiggles don't count."""
    if not bars:
        return []
    out = []
    d = 0
    ext_t, ext_p = bars[0][0], bars[0][1]          # running extreme of the current leg
    piv_t, piv_p = ext_t, ext_p                    # where the current leg started
    for t, _o, h, l, _c in bars:
        if d >= 0 and h > ext_p and d == 1:
            ext_t, ext_p = t, h
        elif d <= 0 and l < ext_p and d == -1:
            ext_t, ext_p = t, l
        if d == 0:
            if h >= piv_p * (1 + pct):
                d, ext_t, ext_p = 1, t, h
            elif l <= piv_p * (1 - pct):
                d, ext_t, ext_p = -1, t, l
            continue
        if d == 1 and l <= ext_p * (1 - pct):
            out.append((1, int(piv_t), piv_p, int(ext_t), ext_p))
            piv_t, piv_p, d, ext_t, ext_p = ext_t, ext_p, -1, t, l
        elif d == -1 and h >= ext_p * (1 + pct):
            out.append((-1, int(piv_t), piv_p, int(ext_t), ext_p))
            piv_t, piv_p, d, ext_t, ext_p = ext_t, ext_p, 1, t, h
    if d != 0 and abs(ext_p / piv_p - 1) >= pct:
        out.append((d, int(piv_t), piv_p, int(ext_t), ext_p))       # the last leg, if it is big enough
    return out


def _q(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    k = (len(s) - 1) * p
    f = int(k)
    return s[f] + (s[min(f + 1, len(s) - 1)] - s[f]) * (k - f)


def _slope(points: list[tuple[int, float]]) -> float | None:
    """Least-squares minutes per trading day."""
    if len(points) < 2:
        return None
    n = len(points)
    mx = sum(x for x, _ in points) / n
    my = sum(y for _, y in points) / n
    den = sum((x - mx) ** 2 for x, _ in points)
    return None if not den else sum((x - mx) * (y - my) for x, y in points) / den


class DayTiming:
    def __init__(self, path: str | Path = "data/daytiming.sqlite", min_days: int = 20):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.executescript(SCHEMA)
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(day_timing)")]
        for c in ("low_after_hod", "low_after_hod_t"):
            if c not in cols:
                self.db.execute(f"ALTER TABLE day_timing ADD COLUMN {c} {'REAL' if c == 'low_after_hod' else 'INTEGER'}")
        self.min_days = min_days
        row = self.db.execute("SELECT value FROM settings WHERE key='swing_pct'").fetchone()
        self.swing_pct = float(row[0]) if row else SWING_PCT

    def set_swing_pct(self, pct: float) -> int:
        """Change the minimum swing (a fraction, 0.05 = 5%), remember it, and recompute the swings of every day
        already recorded from its saved minute bars. Returns how many days were recomputed."""
        if not 0.005 <= pct <= 0.5:
            raise ValueError("minimum swing must be between 0.5% and 50%")
        self.swing_pct = pct
        self.db.execute("INSERT OR REPLACE INTO settings VALUES ('swing_pct', ?)", (str(pct),))
        n = 0
        for day, sym in self.db.execute("SELECT DISTINCT day, symbol FROM day_bars").fetchall():
            bars = self.db.execute("SELECT t, o, h, l, c FROM day_bars WHERE day=? AND symbol=? ORDER BY t",
                                   (day, sym)).fetchall()
            rth = [b for b in bars if OPEN_MIN <= clock_min(int(b[0])) < 16 * 60]
            self.db.execute("DELETE FROM swings WHERE day=? AND symbol=?", (day, sym))
            self.db.executemany("INSERT INTO swings VALUES (?,?,?,?,?,?,?,?)",
                                [(day, sym, k, *sw) for k, sw in enumerate(swings(rth, pct))])
            n += 1
        return n

    def has(self, day: str, sym: str) -> bool:
        return self.db.execute("SELECT 1 FROM day_timing WHERE day=? AND symbol=?", (day, sym)).fetchone() is not None

    def add(self, day: str, sym: str, bars: list[tuple], source: str) -> dict | None:
        t = timing(bars, self.swing_pct)
        if t is None:
            return None
        self.db.executemany("INSERT OR REPLACE INTO day_bars VALUES (?,?,?,?,?,?,?)",
                            [(day, sym, int(b[0]), b[1], b[2], b[3], b[4]) for b in bars])
        self.db.execute("INSERT OR REPLACE INTO day_timing (day, symbol, lod, lod_t, hod, hod_t, low_first, minutes, "
                        "open, close, source, low_after_hod, low_after_hod_t) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (day, sym, t["lod"], t["lod_t"], t["hod"], t["hod_t"], t["low_first"], t["minutes"],
                         t["open"], t["close"], source, t["low_after_hod"], t["low_after_hod_t"]))
        self.db.execute("DELETE FROM swings WHERE day=? AND symbol=?", (day, sym))
        self.db.executemany("INSERT INTO swings VALUES (?,?,?,?,?,?,?,?)",
                            [(day, sym, k, *sw) for k, sw in enumerate(t["swings"])])
        return t

    def stats(self) -> dict:
        rows = self.db.execute("SELECT day, symbol, lod_t, hod_t, low_first, minutes, lod, hod, open, close "
                               "FROM day_timing ORDER BY day").fetchall()
        lows = [clock_min(r[2]) for r in rows]
        highs = [clock_min(r[3]) for r in rows]
        lf = [r for r in rows if r[4]]
        hf = [r for r in rows if not r[4]]

        def dist(xs, as_clock=True):
            f = fmt if as_clock else (lambda v: None if v is None else round(v))
            return {"median": f(_q(xs, 0.5)), "p25": f(_q(xs, 0.25)), "p75": f(_q(xs, 0.75)), "n": len(xs)}
        dates = sorted({r[0] for r in rows})
        idx = {d: i for i, d in enumerate(dates)}
        by_date = []
        for d in dates:
            ds = [r for r in rows if r[0] == d]
            by_date.append({"day": d, "n": len(ds), "low": fmt(_q([clock_min(r[2]) for r in ds], 0.5)),
                            "high": fmt(_q([clock_min(r[3]) for r in ds], 0.5)),
                            "low_first": sum(r[4] for r in ds)})
        recent = dates[-20:]
        pts = lambda col: [(idx[r[0]], clock_min(r[col])) for r in rows if r[0] in recent]   # noqa: E731
        hl = self.db.execute("SELECT hod, hod_t, low_after_hod, low_after_hod_t FROM day_timing "
                             "WHERE low_after_hod IS NOT NULL").fetchall()
        sw = self.db.execute("SELECT day, symbol, dir, t0, p0, t1, p1 FROM swings").fetchall()
        ups = [x for x in sw if x[2] == 1]
        dns = [x for x in sw if x[2] == -1]
        per_day: dict = {}
        for x in sw:
            per_day[(x[0], x[1])] = per_day.get((x[0], x[1]), 0) + 1
        buckets: dict[str, list[int]] = {}
        for x in sw:                                   # where swing lows (start of up legs) and highs fall, by half hour
            m_ = clock_min(x[3])
            key = fmt(m_ - m_ % 30)
            b = buckets.setdefault(key, [0, 0, m_ - m_ % 30])
            b[0 if x[2] == 1 else 1] += 1
        swing_stats = {
            "min_pct": self.swing_pct, "count": len(sw), "per_day": dist(list(per_day.values()), False),
            "up_minutes": dist([(x[5] - x[3]) // 60 for x in ups], False),
            "up_pct": dist([100 * (x[6] / x[4] - 1) for x in ups if x[4]], False),
            "down_minutes": dist([(x[5] - x[3]) // 60 for x in dns], False),
            "down_pct": dist([100 * (1 - x[6] / x[4]) for x in dns if x[4]], False),
            "by_half_hour": [{"time": k, "lows": v[0], "highs": v[1]} for k, v in sorted(buckets.items(), key=lambda kv: kv[1][2])]}
        hod_to_low = {"minutes": dist([(r[3] - r[1]) // 60 for r in hl], False),
                      "pct": dist([100 * (1 - r[2] / r[0]) for r in hl if r[0]], False),
                      "time": dist([clock_min(r[3]) for r in hl])}
        return {"swings": swing_stats, "hod_to_low": hod_to_low,
                "days": len(rows), "dates": len(dates), "enough": len(rows) >= self.min_days, "min_days": self.min_days,
                "low_time": dist(lows), "high_time": dist(highs),
                "low_first_share": round(len(lf) / len(rows), 3) if rows else None,
                "low_to_high_min": dist([r[5] for r in lf], False), "high_to_low_min": dist([r[5] for r in hf], False),
                "low_first_low_time": dist([clock_min(r[2]) for r in lf]),
                "low_first_high_time": dist([clock_min(r[3]) for r in lf]),
                "drift_low_min_per_day": None if len(recent) < 10 else round(_slope(pts(2)) or 0, 1),
                "drift_high_min_per_day": None if len(recent) < 10 else round(_slope(pts(3)) or 0, 1),
                "by_date": by_date[-30:],
                "recent": [{"day": r[0], "symbol": r[1], "low": fmt(clock_min(r[2])), "high": fmt(clock_min(r[3])),
                            "low_first": bool(r[4]), "minutes": r[5],
                            "pct_up_low_to_high": round(r[7] / r[6] - 1, 3) if r[6] else None} for r in rows[-60:]]}


async def collect_loop(dtm: DayTiming, broker, clock, now, symbols_for_day, interval_s: float = 600) -> None:
    """At start, fill past mover days that are missing (up to 40 a run); after 16:05 ET, today's movers.
    symbols_for_day() -> {day: [symbols]}. One IBKR history request every 2 seconds (pacing)."""
    while True:
        try:
            today = clock.to_et(now()).date()
            after_close = clock.to_et(now()).time() >= dt.time(16, 5)
            todo = []
            for day, syms in sorted(symbols_for_day().items(), reverse=True):
                if day == today.isoformat() and not after_close:
                    continue
                todo += [(day, s) for s in syms if not dtm.has(day, s)]
            for day, s in todo[:40]:
                try:
                    bars = await broker.day_minutes(s, dt.date.fromisoformat(day))
                    dtm.add(day, s, bars, "ibkr")
                except Exception:  # noqa: BLE001 - one ticker's history failing must not stop the others
                    log.exception("day timing history failed for %s %s", s, day)
                await asyncio.sleep(2)
        except Exception:  # noqa: BLE001
            log.exception("day timing collection failed")
        await asyncio.sleep(interval_s)
