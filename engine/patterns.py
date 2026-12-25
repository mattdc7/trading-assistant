"""Chart and candlestick patterns with order flow, scored only by their own measured results
(trader request 2026-12-21).

Published tests of candlestick and chart patterns are mixed: most find little or no edge once luck (many
patterns tried) and trading costs are accounted for. So nothing here assumes a pattern works. Every signal is
recorded with what happened next, and the app shows a pattern's odds only from those records:

- timeframes: 1, 5 and 15-min bars (40-bar lookback each, so setups up to about 10 hours), odds kept apart
- outcome: did price move 1 ATR(14, that timeframe) in the signal's direction before 1 ATR against it, within 30 bars
  (a bar touching both counts as a loss); also the move after 5 and 15 bars, in ATR, after the spread
- base rate: the same outcome from ordinary bars (sampled every 5th bar, both directions), so a pattern is
  compared with "any bar on these stocks", not with 50%
- confidence: Wilson interval; "edge" only when the lower bound beats the base rate with a Bonferroni
  correction for the number of patterns tried, and the later 30% of the records (held out) also beat it
- signals on the same ticker and day move together, so the range and the edge test count ticker-days
- below `min_n` records or `min_ticker_days` ticker-days a pattern shows "not enough data"
- demo data (a random walk) is kept in memory only and never counts

Order flow joins each signal as confirm / against / neutral: the signal bar's delta (bought - sold at the
ask/bid) of at least 20% of its volume in the signal's direction or against it. Delta divergence (a new
20-bar high on selling, or a new low on buying) is a signal of its own.
"""
from __future__ import annotations

import math
import sqlite3
import time
from dataclasses import dataclass

PATTERNS = {
    # name: (label, direction)
    "hammer": ("Hammer", 1), "shooting_star": ("Shooting star", -1),
    "bull_engulf": ("Bullish engulfing", 1), "bear_engulf": ("Bearish engulfing", -1),
    "morning_star": ("Morning star", 1), "evening_star": ("Evening star", -1),
    "three_soldiers": ("Three white soldiers", 1), "three_crows": ("Three black crows", -1),
    "inside_up": ("Inside-bar break up", 1), "inside_down": ("Inside-bar break down", -1),
    "marubozu_up": ("Wide green bar", 1), "marubozu_down": ("Wide red bar", -1),
    "bull_flag": ("Bull flag break", 1), "bear_flag": ("Bear flag break", -1),
    "double_bottom": ("Double bottom", 1), "double_top": ("Double top", -1),
    "range_break_up": ("Range breakout", 1), "range_break_down": ("Range breakdown", -1),
    "asc_triangle": ("Ascending triangle break", 1), "desc_triangle": ("Descending triangle break", -1),
    "hl_break": ("Higher low, high broken", 1), "lh_break": ("Lower high, low broken", -1),
    "vwap_reclaim": ("VWAP reclaim", 1), "vwap_loss": ("VWAP lost", -1),
    "delta_div_bull": ("Buying at a new low", 1), "delta_div_bear": ("Selling at a new high", -1),
    "falling_wedge": ("Falling wedge break", 1), "rising_wedge": ("Rising wedge break", -1),
    "sym_triangle_up": ("Pennant/sym. triangle up", 1), "sym_triangle_down": ("Pennant/sym. triangle down", -1),
    "channel_break_up": ("Down channel broken up", 1), "channel_break_down": ("Up channel broken down", -1),
    "inv_head_shoulders": ("Inverse head & shoulders", 1), "head_shoulders": ("Head & shoulders", -1),
    "triple_bottom": ("Triple bottom", 1), "triple_top": ("Triple top", -1),
    "abc_bull": ("ABC pullback, B broken", 1), "abc_bear": ("ABC bounce, B broken", -1),
}
SHORT = {"hammer": "Ham", "shooting_star": "SS", "bull_engulf": "BE", "bear_engulf": "BE", "morning_star": "MS",
         "evening_star": "ES", "three_soldiers": "3W", "three_crows": "3B", "inside_up": "IB", "inside_down": "IB",
         "marubozu_up": "WB", "marubozu_down": "WB", "bull_flag": "Flag", "bear_flag": "Flag", "double_bottom": "DB",
         "double_top": "DT", "range_break_up": "Rng", "range_break_down": "Rng", "asc_triangle": "Tri",
         "desc_triangle": "Tri", "hl_break": "HL", "lh_break": "LH", "vwap_reclaim": "VW", "vwap_loss": "VW",
         "delta_div_bull": "Δdiv", "delta_div_bear": "Δdiv", "falling_wedge": "Wdg", "rising_wedge": "Wdg",
         "sym_triangle_up": "Pen", "sym_triangle_down": "Pen", "channel_break_up": "Chn", "channel_break_down": "Chn",
         "inv_head_shoulders": "iH&S", "head_shoulders": "H&S", "triple_bottom": "TB", "triple_top": "TT",
         "abc_bull": "ABC", "abc_bear": "ABC"}

# footprint entry signals (engine/fpsignals.py), scored the same way
from .fpsignals import FP_PATTERNS  # noqa: E402
from .fpsignals import detect as fp_detect  # noqa: E402

PATTERNS.update({k: (v[0], v[1]) for k, v in FP_PATTERNS.items()})
SHORT.update({k: v[2] for k, v in FP_PATTERNS.items()})

SCHEMA = """
CREATE TABLE IF NOT EXISTS pattern_events (id INTEGER PRIMARY KEY, ts REAL, day TEXT, symbol TEXT, bar_t INTEGER,
  name TEXT, dir INTEGER, flow INTEGER, price REAL, atr REAL, spread REAL,
  hit INTEGER, r5 REAL, r15 REAL, resolved INTEGER DEFAULT 0, tf TEXT DEFAULT '1m');
CREATE INDEX IF NOT EXISTS pe_name ON pattern_events (name, resolved);
"""


@dataclass
class B:
    t: int
    o: float
    h: float
    l: float
    c: float
    v: float


def _bars(raw) -> list[B]:
    return [B(int(b.t), float(b.o), float(b.h), float(b.l), float(b.c), float(b.v)) for b in raw]


TIMEFRAMES = (("1m", 60), ("5m", 300), ("15m", 900))


def _agg(bars: list[B], sec: int) -> list[B]:
    out: list[B] = []
    for b in bars:
        t = b.t - b.t % sec
        if out and out[-1].t == t:
            o = out[-1]
            o.h, o.l, o.c, o.v = max(o.h, b.h), min(o.l, b.l), b.c, o.v + b.v
        else:
            out.append(B(t, b.o, b.h, b.l, b.c, b.v))
    return out


def atr(bars: list[B], n: int = 14) -> float | None:
    if len(bars) < n + 1:
        return None
    trs = [max(b.h - b.l, abs(b.h - p.c), abs(b.l - p.c)) for p, b in zip(bars[-n - 1:-1], bars[-n:])]
    return sum(trs) / n


def _pivots(bars: list[B], k: int = 2) -> tuple[list[int], list[int]]:
    hi, lo = [], []
    for i in range(k, len(bars) - k):
        w = bars[i - k:i + k + 1]
        # a top/bottom shared by neighbouring bars counts once (the first of them)
        if bars[i].h == max(x.h for x in w) and not (hi and i - hi[-1] <= k and bars[hi[-1]].h == bars[i].h):
            hi.append(i)
        if bars[i].l == min(x.l for x in w) and not (lo and i - lo[-1] <= k and bars[lo[-1]].l == bars[i].l):
            lo.append(i)
    return hi, lo


def detect(bars: list[B], a: float, vwap_prev: float | None = None, vwap_now: float | None = None,
           delta: float | None = None) -> list[str]:
    """Pattern names that complete on the last bar. `a` = ATR."""
    if len(bars) < 6 or not a:
        return []
    b, p, q = bars[-1], bars[-2], bars[-3]
    out: list[str] = []
    rng = b.h - b.l
    body = abs(b.c - b.o)
    up, lo = b.h - max(b.o, b.c), min(b.o, b.c) - b.l
    prior = bars[-6:-1]
    # ---- candles
    if rng > 0:
        if lo >= 2 * body and up <= 0.25 * rng and b.l <= min(x.l for x in prior):
            out.append("hammer")
        if up >= 2 * body and lo <= 0.25 * rng and b.h >= max(x.h for x in prior):
            out.append("shooting_star")
        if body >= 0.9 * rng and rng >= 1.5 * a:
            out.append("marubozu_up" if b.c > b.o else "marubozu_down")
    pb = abs(p.c - p.o)
    if p.c < p.o and b.c > b.o and b.o <= p.c and b.c >= p.o and body > pb:
        out.append("bull_engulf")
    if p.c > p.o and b.c < b.o and b.o >= p.c and b.c <= p.o and body > pb:
        out.append("bear_engulf")
    qb, qr = abs(q.c - q.o), q.h - q.l
    if qr > 0 and qb >= 0.6 * qr and pb <= 0.3 * qb:
        mid = (q.o + q.c) / 2
        if q.c < q.o and b.c > b.o and b.c > mid:
            out.append("morning_star")
        if q.c > q.o and b.c < b.o and b.c < mid:
            out.append("evening_star")
    three = bars[-3:]
    if all(x.c > x.o and (x.h - x.l) > 0 and abs(x.c - x.o) >= 0.5 * (x.h - x.l) for x in three) and \
            three[0].c < three[1].c < three[2].c:
        out.append("three_soldiers")
    if all(x.c < x.o and (x.h - x.l) > 0 and abs(x.c - x.o) >= 0.5 * (x.h - x.l) for x in three) and \
            three[0].c > three[1].c > three[2].c:
        out.append("three_crows")
    if p.h < q.h and p.l > q.l:
        if b.c > p.h:
            out.append("inside_up")
        elif b.c < p.l:
            out.append("inside_down")
    # ---- flags: a pole of 3+ ATR in up to 8 bars ending 3-12 bars ago, a pullback of at most half, then a break
    for sign, name in ((1, "bull_flag"), (-1, "bear_flag")):
        for end in range(3, 13):
            if len(bars) < end + 9:
                break
            flag = bars[-end:-1]
            pole_end = bars[-end - 1]
            pole = bars[-end - 9:-end]
            if sign > 0:
                start = min(pole, key=lambda x: x.l).l
                move = pole_end.h - start
                if move < 3 * a or max(x.h for x in flag) > pole_end.h:
                    continue
                if pole_end.h - min(x.l for x in flag) > 0.5 * move:
                    continue
                trig = b.c > max(x.h for x in flag)
            else:
                start = max(pole, key=lambda x: x.h).h
                move = start - pole_end.l
                if move < 3 * a or min(x.l for x in flag) < pole_end.l:
                    continue
                if max(x.h for x in flag) - pole_end.l > 0.5 * move:
                    continue
                trig = b.c < min(x.l for x in flag)
            fv = sum(x.v for x in flag) / len(flag)
            pv = sum(x.v for x in pole) / len(pole)
            if trig and fv < pv:
                out.append(name)
            break
    # ---- double top / bottom, triangles, structure (pivots before the last bar)
    look = bars[-41:-1]
    hi, lw = _pivots(look)
    if len(hi) >= 2:
        i, j = hi[-2], hi[-1]
        if j - i >= 5 and abs(look[i].h - look[j].h) <= 0.3 * a:
            neck = min(x.l for x in look[i:j + 1])
            if b.c < neck <= p.c:
                out.append("double_top")
    if len(lw) >= 2:
        i, j = lw[-2], lw[-1]
        if j - i >= 5 and abs(look[i].l - look[j].l) <= 0.3 * a:
            neck = max(x.h for x in look[i:j + 1])
            if b.c > neck >= p.c:
                out.append("double_bottom")
    if len(hi) >= 2 and len(lw) >= 2:
        h1, h2, l1, l2 = look[hi[-2]].h, look[hi[-1]].h, look[lw[-2]].l, look[lw[-1]].l
        if abs(h1 - h2) <= 0.25 * a and l2 > l1 + 0.25 * a and b.c > max(h1, h2) >= p.c:
            out.append("asc_triangle")
        if abs(l1 - l2) <= 0.25 * a and h2 < h1 - 0.25 * a and b.c < min(l1, l2) <= p.c:
            out.append("desc_triangle")
        if l2 > l1 and b.c > h2 >= p.c and "asc_triangle" not in out:
            out.append("hl_break")
        if h2 < h1 and b.c < l2 <= p.c and "desc_triangle" not in out:
            out.append("lh_break")
    out += _multi(look, hi, lw, b, p, a)
    # ---- range break: 8 bars within 1.5 ATR, then a close outside
    box = bars[-9:-1]
    top, bot = max(x.h for x in box), min(x.l for x in box)
    if top - bot <= 1.5 * a:
        if b.c > top:
            out.append("range_break_up")
        elif b.c < bot:
            out.append("range_break_down")
    # ---- VWAP
    if vwap_prev is not None and vwap_now is not None:
        if p.c < vwap_prev and b.c > vwap_now:
            out.append("vwap_reclaim")
        elif p.c > vwap_prev and b.c < vwap_now:
            out.append("vwap_loss")
    # ---- delta divergence
    if delta is not None and b.v > 0 and len(bars) >= 21:
        last20 = bars[-21:-1]
        if b.h > max(x.h for x in last20) and delta < -0.2 * b.v:
            out.append("delta_div_bear")
        if b.l < min(x.l for x in last20) and delta > 0.2 * b.v:
            out.append("delta_div_bull")
    return out


def _line(i1: int, y1: float, i2: int, y2: float, x: int) -> float:
    return y1 + (y2 - y1) * (x - i1) / (i2 - i1)


def _multi(look: list[B], hi: list[int], lw: list[int], b: B, p: B, a: float) -> list[str]:
    """Multi-candle setups from the pivots of the last 40 bars: wedges, pennants, channels, head & shoulders,
    triple tops/bottoms and ABC moves. Each one only fires on the bar that breaks its line or level."""
    out: list[str] = []
    x = len(look)                                     # the current bar, in `look` positions
    if len(hi) >= 2 and len(lw) >= 2:
        (h1, h2), (l1, l2) = hi[-2:], lw[-2:]
        if h2 != h1 and l2 != l1:
            sh = (look[h2].h - look[h1].h) / (h2 - h1)          # slope of the highs per bar
            sl = (look[l2].l - look[l1].l) / (l2 - l1)          # slope of the lows
            top = _line(h1, look[h1].h, h2, look[h2].h, x)
            bot = _line(l1, look[l1].l, l2, look[l2].l, x)
            top_p = _line(h1, look[h1].h, h2, look[h2].h, x - 1)
            bot_p = _line(l1, look[l1].l, l2, look[l2].l, x - 1)
            up_break, dn_break = b.c > top >= 0 and p.c <= top_p, b.c < bot and p.c >= bot_p
            flat = 0.02 * a
            if sh > flat and sl > flat:                        # both rising
                if sl > sh * 1.3 and dn_break:
                    out.append("rising_wedge")                 # lows rising faster: converging up
                elif abs(sh - sl) <= 0.3 * max(sh, sl) and dn_break:
                    out.append("channel_break_down")
            if sh < -flat and sl < -flat:                      # both falling
                if -sh > -sl * 1.3 and up_break:
                    out.append("falling_wedge")
                elif abs(sh - sl) <= 0.3 * max(-sh, -sl) and up_break:
                    out.append("channel_break_up")
            if sh < -flat and sl > flat:                       # converging from both sides
                if up_break:
                    out.append("sym_triangle_up")
                elif dn_break:
                    out.append("sym_triangle_down")
    if len(hi) >= 3:
        i, j, k = hi[-3:]
        ls, hd, rs = look[i].h, look[j].h, look[k].h
        neck = min(x_.l for x_ in look[i:k + 1])
        if hd - max(ls, rs) >= 0.5 * a and abs(ls - rs) <= 0.5 * a and b.c < neck <= p.c:
            out.append("head_shoulders")
        if max(ls, hd, rs) - min(ls, hd, rs) <= 0.3 * a and k - i >= 8 and b.c < neck <= p.c:
            out.append("triple_top")
    if len(lw) >= 3:
        i, j, k = lw[-3:]
        ls, hd, rs = look[i].l, look[j].l, look[k].l
        neck = max(x_.h for x_ in look[i:k + 1])
        if min(ls, rs) - hd >= 0.5 * a and abs(ls - rs) <= 0.5 * a and b.c > neck >= p.c:
            out.append("inv_head_shoulders")
        if max(ls, hd, rs) - min(ls, hd, rs) <= 0.3 * a and k - i >= 8 and b.c > neck >= p.c:
            out.append("triple_bottom")
    # ABC: the last four turning points alternate high/low
    piv = sorted([(i, "H", look[i].h) for i in hi] + [(i, "L", look[i].l) for i in lw])
    alt: list[tuple] = []
    for q in piv:
        if alt and alt[-1][1] == q[1]:
            if (q[1] == "H" and q[2] >= alt[-1][2]) or (q[1] == "L" and q[2] <= alt[-1][2]):
                alt[-1] = q
            continue
        alt.append(q)
    if len(alt) >= 4:
        s0, pa, pb, pc = alt[-4:]
        if s0[1] == "H" and pa[2] < s0[2] and pb[2] < s0[2] and pc[2] < pa[2] and s0[2] - pc[2] >= 2 * a \
                and b.c > pb[2] >= p.c:
            out.append("abc_bull")                       # down A, bounce B, lower C, then back over B
        if s0[1] == "L" and pa[2] > s0[2] and pb[2] > s0[2] and pc[2] > pa[2] and pc[2] - s0[2] >= 2 * a \
                and b.c < pb[2] <= p.c:
            out.append("abc_bear")
    return out


def flow_state(direction: int, delta: float | None, vol: float) -> int:
    """+1 the bar's buying/selling agrees with the signal, -1 it disagrees, 0 no clear flow or no data."""
    if delta is None or vol <= 0 or abs(delta) < 0.2 * vol:
        return 0
    return 1 if (delta > 0) == (direction > 0) else -1


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    ph = k / n
    d = 1 + z * z / n
    c = ph + z * z / (2 * n)
    r = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n))
    return (c - r) / d, (c + r) / d


def z_for(alpha: float) -> float:
    """One-sided normal quantile for small alpha (bisection on erfc)."""
    lo, hi = 0.0, 10.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if 0.5 * math.erfc(mid / math.sqrt(2)) > alpha:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


class PatternBook:
    def __init__(self, cfg, engine, path: str, demo: bool = False):
        self.cfg = cfg
        self.engine = engine
        self.demo = demo
        pc = cfg.get("patterns", {}) if cfg is not None else {}
        self.min_n = int(pc.get("min_n", 30))
        self.horizon = int(pc.get("horizon_bars", 30))
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.executescript(SCHEMA)
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(pattern_events)")]
        if "tf" not in cols:                                  # records from before 5/15-min were added
            self.db.execute("ALTER TABLE pattern_events ADD COLUMN tf TEXT DEFAULT '1m'")
        self.min_days = int(pc.get("min_ticker_days", 10))
        self.latest: dict[str, list[dict]] = {}       # symbol -> signals on its last few bars
        self._stats: dict | None = None
        self._stats_at = 0.0
        self._seen: dict[str, int] = {}              # symbol -> last bar time handled
        self._count: dict[str, int] = {}
        engine.trade_hooks.append(self.on_trade)
        engine.patterns = self

    # ------------------------------------------------------------------ live
    def on_trade(self, sym: str, ts: float, price) -> None:
        m = self.engine._m(sym)
        if not any(tf == "1m" for tf, _ in m.completed):
            return
        raw = m.bars_1m.bars[-41 * 15:]
        if not raw or self._seen.get(sym) == raw[-1].t:
            return
        self._seen[sym] = raw[-1].t
        one = _bars(raw)
        flow = {f.t: f for f in list(m.flow.m1.bars)[-41 * 15:]}
        q = m.quote
        spread = float(q.ask - q.bid) if q is not None and q.ask and q.bid else 0.0
        end = one[-1].t + 60                                 # the minute that just closed ends here
        for tf, sec in TIMEFRAMES:
            if end % sec:
                continue                                     # a 5/15-min bar closes only on its boundary
            bars = one[-80:] if sec == 60 else _agg(one, sec)[-80:]
            if not bars or bars[-1].t + sec != end:
                continue
            self._on_bar(sym, ts, tf, sec, bars, m, flow, spread)

    def _on_bar(self, sym, ts, tf, sec, bars, m, flow, spread) -> None:
        self.resolve(sym, bars, tf)
        a = atr(bars)
        if not a:
            return
        fl_bars = [flow.get(t) for t in range(bars[-1].t, bars[-1].t + sec, 60)]
        got = [f for f in fl_bars if f is not None and f.v]
        delta = float(sum(f.buy - f.sell for f in got)) if got else None
        pts = m.vwap_segments[-1].points if m.vwap_segments else []
        vnow = float(pts[-1][1]) if pts and pts[-1][1] is not None else None
        vprev = None
        for t_, v_ in reversed(pts):
            if t_ < bars[-1].t and v_ is not None:
                vprev = float(v_)
                break
        names = detect(bars, a, vprev, vnow, delta)
        day = self.engine.clock.to_et(bars[-1].t).date().isoformat()
        extra = {}
        try:
            for s_ in self._fp_signals(bars, sec, m, a, vnow, day):
                names.append(s_["name"])
                extra[s_["name"]] = s_
        except Exception:  # noqa: BLE001 - a footprint read must never stop the pattern book
            import logging
            logging.getLogger(__name__).exception("footprint signals failed for %s", sym)
        ins = ("INSERT INTO pattern_events (ts, day, symbol, bar_t, name, dir, flow, price, atr, spread, tf) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,?)")
        sigs = []
        for nm in names:
            d = PATTERNS[nm][1]
            fl = flow_state(d, delta, bars[-1].v)
            self.db.execute(ins, (ts, day, sym, bars[-1].t, nm, d, fl, bars[-1].c, a, spread, tf))
            sg = {"name": nm, "label": PATTERNS[nm][0], "short": SHORT[nm], "dir": d, "flow": fl, "tf": tf,
                  "bar_t": bars[-1].t, "price": bars[-1].c}
            if nm in extra:
                sg.update(fp=True, reason=extra[nm]["reason"], stop=extra[nm]["stop"])
            sigs.append(sg)
        # base rate: every 5th bar of each timeframe, both directions
        key = f"{sym}|{tf}"
        self._count[key] = self._count.get(key, 0) + 1
        if self._count[key] % 5 == 0:
            for d in (1, -1):
                self.db.execute(ins, (ts, day, sym, bars[-1].t, "_base", d, 0, bars[-1].c, a, spread, tf))
        old = self.latest.get(sym, [])
        # chart patterns stay an hour; footprint signals stay for the day (up to 40)
        pat = [s_ for s_ in old + sigs if not s_.get("fp") and bars[-1].t - s_["bar_t"] <= 3600][-12:]
        fps = [s_ for s_ in old + sigs if s_.get("fp") and bars[-1].t - s_["bar_t"] <= 16 * 3600][-40:]
        self.latest[sym] = sorted(pat + fps, key=lambda x: x["bar_t"])

    def _fp_signals(self, bars, sec, m, a, vwap, day) -> list[dict]:
        """The footprint of each of the last bars (minutes summed for 5/15-min), the day's high and low so far."""
        fp = m.flow.fp
        look = bars[-23:]
        cells = []
        for b in look:
            agg: dict[float, list] = {}
            for t in range(b.t, b.t + sec, 60):
                for px, v in (fp.get(t) or {}).items():
                    c = agg.setdefault(float(px), [0, 0, 0])
                    c[0] += v[0]; c[1] += v[1]; c[2] += v[2]
            cells.append(agg)
        to_et = self.engine.clock.to_et
        today = [b for b in m.bars_1m.bars[-1000:] if to_et(b.t).date().isoformat() == day and b.t <= bars[-1].t + sec]
        hod = max(float(b.h) for b in today) if today else None
        lod = min(float(b.l) for b in today) if today else None
        tick = 0.01 if bars[-1].c >= 1 else 0.0001
        return fp_detect(look, cells, a, tick, hod, lod, vwap)

    def resolve(self, sym: str, bars: list[B], tf: str = "1m") -> None:
        rows = self.db.execute("SELECT id, bar_t, dir, price, atr, spread FROM pattern_events "
                               "WHERE symbol=? AND resolved=0 AND tf=?", (sym, tf)).fetchall()
        for rid, bt, d, px, a, spread in rows:
            after = [b for b in bars if b.t > bt]
            if not after and bars and bars[0].t > bt:
                self.db.execute("UPDATE pattern_events SET resolved=2 WHERE id=?", (rid,))    # bars no longer kept
                continue
            hit = None
            for b in after[: self.horizon]:
                good = b.h >= px + a if d > 0 else b.l <= px - a
                bad = b.l <= px - a if d > 0 else b.h >= px + a
                if bad:
                    hit = 0
                    break
                if good:
                    hit = 1
                    break
            cost = (spread or 0) / a if a else 0
            r = lambda k: None if len(after) < k else round(d * (after[k - 1].c - px) / a - cost, 3)
            if hit is not None or len(after) >= self.horizon:
                self.db.execute("UPDATE pattern_events SET hit=?, r5=?, r15=?, resolved=1 WHERE id=?",
                                (hit if hit is not None else 0, r(5), r(15), rid))

    # ------------------------------------------------------------------ statistics
    def stats(self, force: bool = False) -> dict:
        """Per pattern and timeframe (all order flow, and each flow state). Signals on the same ticker and day
        are not independent, so the range and the edge test count ticker-days, not signals."""
        if not force and self._stats is not None and time.time() - self._stats_at < 60:
            return self._stats
        rows = self.db.execute("SELECT name, dir, flow, hit, r15, ts, symbol, day, tf FROM pattern_events "
                               "WHERE resolved=1 ORDER BY ts").fetchall()
        base: dict[tuple, list] = {}
        by: dict[tuple, list] = {}
        for name, d, fl, hit, r15, ts, sym, day, tf in rows:
            if name == "_base":
                b = base.setdefault((tf, d), [0, 0])
                b[0] += hit or 0
                b[1] += 1
                continue
            for key in ((name, tf, None), (name, tf, fl)):
                by.setdefault(key, []).append((hit or 0, r15, f"{sym}|{day}"))
        tried = max(1, len(PATTERNS) * 3 * len(TIMEFRAMES))
        z = z_for(0.05 / tried)
        out = {}
        for (name, tf, fl), xs in by.items():
            n = len(xs)
            k = sum(h for h, _, _ in xs)
            clusters: dict[str, list] = {}
            for h, _, c in xs:
                clusters.setdefault(c, []).append(h)
            n_eff = len(clusters)
            k_eff = sum(sum(v) / len(v) for v in clusters.values())     # each ticker-day counts once
            d = PATTERNS[name][1]
            bb = base.get((tf, d))
            br = bb[0] / bb[1] if bb and bb[1] else None
            lo, hi = wilson(round(k_eff), n_eff)
            lo_adj, _ = wilson(round(k_eff), n_eff, z)
            cut = int(n * 0.7)
            test = xs[cut:]
            t_rate = sum(h for h, _, _ in test) / len(test) if test else None
            r15 = [r for _, r, _ in xs if r is not None]
            enough = n >= self.min_n and n_eff >= self.min_days
            out[f"{name}|{tf}|{'' if fl is None else fl}"] = {
                "n": n, "days": n_eff, "rate": round(k / n, 3), "ci": [round(lo, 3), round(hi, 3)],
                "base": None if br is None else round(br, 3),
                "avg_r15_atr": round(sum(r15) / len(r15), 3) if r15 else None,
                "held_out_rate": None if t_rate is None else round(t_rate, 3),
                "edge": bool(enough and br is not None and lo_adj > br and t_rate is not None and t_rate > br),
                "enough": enough}
        self._stats = {"patterns": out, "tried": tried,
                       "base": {f"{tf}|{d}": round(v[0] / v[1], 3) for (tf, d), v in base.items() if v[1]},
                       "base_n": {f"{tf}|{d}": v[1] for (tf, d), v in base.items()}}
        self._stats_at = time.time()
        return self._stats

    def snapshot(self, sym: str) -> dict:
        st = self.stats()
        sigs = []
        for s in self.latest.get(sym, []):
            one = st["patterns"].get(f"{s['name']}|{s['tf']}|{s['flow']}") or st["patterns"].get(f"{s['name']}|{s['tf']}|") or {}
            sigs.append({**s, "stats": one})
        # a simple read of the latest bar: signals that have shown an edge count; untested ones don't
        last_t = max((s["bar_t"] for s in sigs), default=None)
        now = [s for s in sigs if s["bar_t"] == last_t]
        lean = sum(s["dir"] for s in now if s["stats"].get("edge"))
        fp = [s_ for s_ in sigs if s_.get("fp")]
        return {"signals": [s_ for s_ in sigs if not s_.get("fp")][-8:], "fp_signals": fp, "lean": 0 if not lean else (1 if lean > 0 else -1), "demo": self.demo,
                "base": st["base"], "base_n": st["base_n"], "min_n": self.min_n, "min_days": self.min_days}
