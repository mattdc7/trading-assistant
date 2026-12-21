"""Per-ticker market state: session highs/lows, reference high/low, VWAP, bars (SPEC §2, §7)."""
from __future__ import annotations

from collections import deque

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from ..models import ZERO, D, Quote
from ..orderflow import OrderFlow
from ..signals import MicroSignals, parabolic
from ..sessions import Session, SessionClock


@dataclass
class Bar:
    t: int                 # bar start, epoch seconds
    o: Decimal
    h: Decimal
    l: Decimal
    c: Decimal
    v: int = 0

    def to_json(self) -> dict:
        return {"time": self.t, "open": float(self.o), "high": float(self.h),
                "low": float(self.l), "close": float(self.c), "volume": self.v}


class BarBuilder:
    """Builds live bars of `seconds` length from trades. Completed bars are kept in `bars`."""

    def __init__(self, seconds: int, keep: int = 5000):
        self.seconds = seconds
        self.keep = keep
        self.bars: list[Bar] = []      # completed
        self.current: Bar | None = None

    def on_trade(self, ts: float, price: Decimal, size: int) -> Bar | None:
        """Returns the bar that just completed, if any."""
        start = int(ts) - int(ts) % self.seconds
        done = None
        if self.current is None or start > self.current.t:
            if self.current is not None:
                self.bars.append(self.current)
                if len(self.bars) > self.keep:
                    del self.bars[: len(self.bars) - self.keep]
                done = self.current
            self.current = Bar(start, price, price, price, price, size)
        else:
            b = self.current
            b.h = max(b.h, price)
            b.l = min(b.l, price)
            b.c = price
            b.v += size
        return done

    @property
    def last_completed(self) -> Bar | None:
        return self.bars[-1] if self.bars else None


@dataclass
class VwapSegment:
    anchor: dt.datetime
    pv: Decimal = ZERO
    vol: int = 0
    points: list = field(default_factory=list)   # (epoch, vwap) for drawing

    @property
    def value(self) -> Decimal | None:
        return (self.pv / self.vol) if self.vol else None


class TickerState:
    def __init__(self, symbol: str, clock: SessionClock, prev_close: Decimal | None = None, cfg=None):
        self.symbol = symbol
        self.luld = None
        if cfg is not None and cfg.get("halts", {}).get("enabled", False):
            from ..halts import LuldTracker
            self.luld = LuldTracker(symbol, cfg, tier1=symbol in list(cfg.halts.tier1_symbols))
            self.luld.set_prev_close(prev_close)
        self.clock = clock
        self.prev_close = prev_close
        self.quote: Quote | None = None
        self.last: Decimal | None = None
        self.day: dt.date | None = None
        self.pm_high = self.pm_low = None
        self.hod = self.lod = None
        self.ah_high = self.ah_low = None
        self.vwap_segments: list[VwapSegment] = []
        self.bars_5s = BarBuilder(5)
        self.bars_1m = BarBuilder(60)
        self.session: Session | None = None
        self.tape: deque = deque(maxlen=80)          # time & sales: (ts, price, size, side) newest last
        self.daily: list[dict] = []                  # daily bars before today (history from the broker)
        self.multiday: list[dict] = []               # 5-min bars of the days before today (5/15-min charts)
        self.prev1m: list[dict] = []                 # 1-min bars of the previous day (fills the 1-min chart)
        self.cfg = cfg
        self.flow = OrderFlow()                      # order-flow values (SPEC §9)
        self.micro = MicroSignals(cfg)               # failed HOD test, weakness (SPEC §2)
        self.completed: list = []
        self.run = None                              # multi-day run state (engine/runs.py)

    # ---- inputs -------------------------------------------------------
    def on_quote(self, q: Quote) -> None:
        self.quote = q
        self.flow.on_quote(q)

    def on_trade(self, ts: float, price, size: int) -> None:
        price = D(price)
        et = self.clock.to_et(ts)
        sess = self.clock.session(ts)
        self.session = sess
        if sess is Session.PRE and self.day != et.date():
            self._new_day(et.date())
        self.last = price
        q = self.quote
        side = "" if q is None else ("buy" if price >= q.ask else "sell" if price <= q.bid else "mid")
        self.tape.append((ts, float(price), int(size), side))
        anchor0 = self.clock.session_anchor(ts)
        if self.flow.anchor != anchor0:
            self.flow.reset_session(anchor0)
        flow_side = self.flow.on_trade(ts, price, size)
        if sess is Session.PRE:
            self.pm_high = price if self.pm_high is None else max(self.pm_high, price)
            self.pm_low = price if self.pm_low is None else min(self.pm_low, price)
        elif sess is Session.REGULAR:
            self.hod = price if self.hod is None else max(self.hod, price)
            self.lod = price if self.lod is None else min(self.lod, price)
        elif sess is Session.AFTER:
            self.ah_high = price if self.ah_high is None else max(self.ah_high, price)
            self.ah_low = price if self.ah_low is None else min(self.ah_low, price)
        # VWAP: fresh segment at each session start
        anchor = self.clock.session_anchor(ts)
        if not self.vwap_segments or self.vwap_segments[-1].anchor != anchor:
            self.vwap_segments.append(VwapSegment(anchor))
        seg = self.vwap_segments[-1]
        seg.pv += price * size
        seg.vol += size
        seg.points.append((int(ts), seg.value))
        if self.luld is not None:
            self.luld.on_trade(ts, et, price)
        self.last_trade_ts = ts
        self.completed = [(tf, b) for tf, b in (("5s", self.bars_5s.on_trade(ts, price, size)),
                                                ("1m", self.bars_1m.on_trade(ts, price, size))) if b is not None]
        for tf, b in self.completed:
            self.micro.on_bar(tf, b, price, ts)
        self.micro.on_trade(ts, price, int(size), flow_side, self.reference_high)

    def run_info(self) -> dict | None:
        """Multi-day run context (SPEC §11): Day N, run %, run high, drawdown, 50% retrace warning."""
        from ..runs import current_run
        mp = float(self.cfg.movers.mover_pct) if self.cfg is not None and "movers" in self.cfg else 0.30
        highs = [x for x in (self.pm_high, self.hod, self.ah_high) if x is not None]
        try:
            return current_run(self.daily, self.prev_close, self.last, max(highs) if highs else None, mp)
        except (KeyError, TypeError, ValueError):
            return None

    def parabolic(self) -> str | None:
        """Why the latest 1-min candle (forming, else the last completed) is parabolic (SPEC §2)."""
        today = [b for b in self.bars_1m.bars if self.day is None or self.clock.to_et(b.t).date() == self.day]
        cur = self.bars_1m.current
        why = parabolic(today, cur, self.cfg) if cur is not None else None
        if why is None and today:
            why = parabolic(today[:-1], today[-1], self.cfg)
        return why

    def seed_history(self, bars: list) -> int:
        """Today's 1-minute history from the broker [(start_ts, o, h, l, c, volume)], so PM high/low, HOD/LOD,
        AH high/low, VWAP and the 1-min chart are right even when the app starts mid-day. Only bars before the
        first live bar are used. Returns how many were added."""
        first_live = self.bars_1m.bars[0].t if self.bars_1m.bars else (self.bars_1m.current.t if self.bars_1m.current else None)
        hist = sorted(b for b in bars if first_live is None or b[0] < first_live)
        if not hist:
            return 0
        segs: dict = {}
        out: list[Bar] = []
        for ts, o, h, l, c, v in hist:
            o, h, l, c = D(o), D(h), D(l), D(c)
            et = self.clock.to_et(ts)
            if self.day is None or et.date() > self.day:
                if self.day is not None:
                    out, segs = [], {}
                self._new_day(et.date())
            sess = self.clock.session(ts)
            if sess is Session.PRE:
                self.pm_high = h if self.pm_high is None else max(self.pm_high, h)
                self.pm_low = l if self.pm_low is None else min(self.pm_low, l)
            elif sess is Session.REGULAR:
                self.hod = h if self.hod is None else max(self.hod, h)
                self.lod = l if self.lod is None else min(self.lod, l)
                if self.luld is not None and self.luld.ref is None:
                    self.luld.on_trade(ts, et, o)                 # opening price -> first band reference
            elif sess is Session.AFTER:
                self.ah_high = h if self.ah_high is None else max(self.ah_high, h)
                self.ah_low = l if self.ah_low is None else min(self.ah_low, l)
            anchor = self.clock.session_anchor(ts)
            seg = segs.setdefault(anchor, VwapSegment(anchor))
            seg.pv += (h + l + c) / 3 * int(v)
            seg.vol += int(v)
            if seg.vol:
                seg.points.append((int(ts), seg.value))
            out.append(Bar(int(ts), o, h, l, c, int(v)))
        self.bars_1m.bars = out + self.bars_1m.bars
        live = {s.anchor: s for s in self.vwap_segments}
        for anchor, seg in segs.items():
            if anchor in live:                                   # same session: history first, then live
                lv = live[anchor]
                lv.pv += seg.pv
                lv.vol += seg.vol
                lv.points = seg.points + lv.points
            else:
                self.vwap_segments.append(seg)
        self.vwap_segments.sort(key=lambda s: s.anchor)
        if self.last is None:
            self.last = D(hist[-1][4])
        return len(out)

    def seed_5s(self, bars: list) -> int:
        """Recent 5-second bars from the broker [(start_ts, o, h, l, c, volume)] in front of the live ones."""
        first_live = self.bars_5s.bars[0].t if self.bars_5s.bars else (self.bars_5s.current.t if self.bars_5s.current else None)
        hist = [Bar(int(b[0]), D(b[1]), D(b[2]), D(b[3]), D(b[4]), int(b[5])) for b in sorted(bars)
                if first_live is None or b[0] < first_live]
        self.bars_5s.bars = hist + self.bars_5s.bars
        return len(hist)

    def _new_day(self, day: dt.date) -> None:
        self.day = day
        self.pm_high = self.pm_low = self.hod = self.lod = self.ah_high = self.ah_low = None

    def set_prev_close(self, pc) -> None:
        self.prev_close = D(pc) if pc is not None else None
        if self.luld is not None:
            self.luld.set_prev_close(self.prev_close)

    def halt_bands(self, ts: float):
        return self.luld.bands(self.clock.to_et(ts)) if self.luld is not None else None

    # ---- derived ------------------------------------------------------
    @property
    def vwap(self) -> Decimal | None:
        return self.vwap_segments[-1].value if self.vwap_segments else None

    @property
    def reference_high(self) -> Decimal | None:
        """PM high in pre-market; HOD from 9:30 on (AH/overnight keep the regular HOD) (SPEC §2)."""
        if self.session is Session.PRE:
            return self.pm_high
        return self.hod if self.hod is not None else self.pm_high

    @property
    def auto_high(self) -> Decimal | None:
        """High the auto risk level uses: after 16:00, the after-hours high once there is one."""
        if self.session in (Session.AFTER, Session.OVERNIGHT) and self.ah_high is not None:
            return self.ah_high
        return self.reference_high

    @property
    def auto_low(self) -> Decimal | None:
        if self.session in (Session.AFTER, Session.OVERNIGHT) and self.ah_low is not None:
            return self.ah_low
        return self.reference_low

    @property
    def reference_low(self) -> Decimal | None:
        if self.session is Session.PRE:
            return self.pm_low
        return self.lod if self.lod is not None else self.pm_low

    @property
    def pct_up_on_day(self) -> Decimal | None:
        if self.prev_close and self.last is not None:
            return self.last / self.prev_close - 1
        return None

    @property
    def pct_down_from_high(self) -> Decimal | None:
        h = self.reference_high
        if h and self.last is not None:
            return (h - self.last) / h
        return None

    @property
    def session_high(self) -> tuple[Decimal | None, str]:
        """The current session's high for the % lines (trader 2026-12-20): PM high in pre-market, HOD in regular
        hours, AH high after 16:00 and overnight (the regular HOD until the first after-hours print)."""
        if self.session is Session.PRE:
            return self.pm_high, "PM high"
        if self.session in (Session.AFTER, Session.OVERNIGHT) and self.ah_high is not None:
            return self.ah_high, "AH high"
        if self.hod is not None:
            return self.hod, "HOD"
        return self.pm_high, "PM high"

    def reversion_levels(self, tiers) -> list[tuple[Decimal, Decimal]]:
        h = self.session_high[0]
        if h is None:
            return []
        return [(D(t), h * (1 - D(t))) for t in tiers]

    def snapshot(self, tiers) -> dict:
        f = lambda x: None if x is None else float(x)
        return {
            "symbol": self.symbol,
            "last": f(self.last),
            "bid": f(self.quote.bid) if self.quote else None,
            "ask": f(self.quote.ask) if self.quote else None,
            "session": self.session.value if self.session else None,
            "pm_high": f(self.pm_high), "pm_low": f(self.pm_low),
            "hod": f(self.hod), "lod": f(self.lod),
            "ah_high": f(self.ah_high), "ah_low": f(self.ah_low),
            "ref_high": f(self.reference_high), "ref_low": f(self.reference_low),
            "vwap": f(self.vwap),
            "pct_up": f(self.pct_up_on_day),
            "pct_down_from_high": f(self.pct_down_from_high),
            "reversion": [[float(t), float(p)] for t, p in self.reversion_levels(tiers)],
            "reversion_from": self.session_high[1],
        }
