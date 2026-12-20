"""Micro signals for entry timing (SPEC §2 short-setup terms, §5.3, §9).

- Failed HOD test of the reference high (decides front side / back side for shorts)
- Parabolic 1-min candle
- Weakness after a new HOD (needs tick-by-tick trades for the sell share)

All numbers come from config `signals` (starting values approved in the spec, PLACEHOLDER where marked).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .models import D


def _c(cfg, key, default):
    s = cfg.get("signals", {}) if cfg is not None else {}
    return D(s.get(key, default)) if not isinstance(default, int) else int(s.get(key, default))


# ---------------------------------------------------------------------- parabolic
def parabolic(bars: list, current, cfg=None) -> str | None:
    """Why the latest 1-min candle is parabolic, or None (SPEC §2). `bars` are today's completed 1-min bars
    (objects with o/h/l/c), `current` the candle being judged (the forming one, or the last completed)."""
    if current is None:
        return None
    up_pct = _c(cfg, "parabolic_up_pct", "0.10")
    range_mult = _c(cfg, "parabolic_range_mult", "3")
    run_pct = _c(cfg, "parabolic_run_pct", "0.25")
    prior = [b for b in bars if b.t < current.t]
    if prior:
        pc = prior[-1].c
        if pc > 0 and current.h / pc - 1 >= up_pct:
            return f"up {float(current.h / pc - 1) * 100:.0f}% from the previous 1-min close"
        ranges = [b.h - b.l for b in prior]
        avg = sum(ranges) / len(ranges)
        if avg > 0 and len(prior) >= 5 and (current.h - current.l) >= range_mult * avg:
            return f"range {float((current.h - current.l) / avg):.1f}x today's average 1-min range"
    for span in (3, 4, 5):
        # the span is the current candle plus the span-1 before it; compare with the close just before the span
        if len(prior) >= span:
            ref = prior[-span].c
            if ref > 0 and current.h / ref - 1 >= run_pct:
                return f"up {float(current.h / ref - 1) * 100:.0f}% over the last {span} candles"
    return None


# ---------------------------------------------------------------------- failed HOD test
@dataclass
class HodTest:
    """State machine for one reference high (SPEC §2, Failed HOD test):
    1. pullback >= 3% from the high AND a completed 1-min candle below it
    2. return to within 1% of the high (a print above it is a new high: start over)
    3. a lower 5-sec high below the retest high, and price >= 1% below the retest high -> FAILED (back side)
    """
    high: Decimal | None = None
    state: str = "none"            # none | wait_pullback | pulled | retest | failed
    retest_high: Decimal | None = None
    retest_since: int = 0
    failed_ts: float | None = None
    def __post_init__(self):
        self.reset(self.high)

    def reset(self, high: Decimal | None) -> None:
        self.high = high
        self.state = "wait_pullback" if high is not None else "none"
        self.retest_high = None
        self.failed_ts = None
        self._pulled = False
        self._candle_below = False
        self._lower_high = False

    def on_trade(self, ts: float, price: Decimal, pullback: Decimal, near: Decimal, fail_drop: Decimal) -> str | None:
        h = self.high
        if h is None:
            return None
        if self.state == "wait_pullback":
            if price <= h * (1 - pullback):
                self._pulled = True
            if self._pulled and self._candle_below:
                self.state = "pulled"
        if self.state == "pulled" and price >= h * (1 - near) and price <= h:
            self.state = "retest"
            self.retest_high = price
            self.retest_since = int(ts)
            return "retest"
        if self.state == "retest":
            if price > (self.retest_high or price):
                self.retest_high = price
                self.retest_since = int(ts)          # a higher retest print: the lower high must come after it
                self._lower_high = False
        return None

    def on_1m(self, bar) -> None:
        if self.high is not None and self.state == "wait_pullback" and bar.h < self.high:
            self._candle_below = True
            if self._pulled:
                self.state = "pulled"

    def on_5s(self, bar, price: Decimal, fail_drop: Decimal, ts: float) -> str | None:
        """A completed 5-sec bar: a lower high below the retest high, then price 1% below it -> failed."""
        if self.state != "retest" or self.retest_high is None:
            return None
        if bar.t >= self.retest_since and bar.h < self.retest_high:
            self._lower_high = True
        if self._lower_high and price <= self.retest_high * (1 - fail_drop):
            self.state = "failed"
            self.failed_ts = ts
            return "failed"
        return None

    def check_drop(self, price: Decimal, fail_drop: Decimal, ts: float) -> str | None:
        if self.state == "retest" and self._lower_high and self.retest_high is not None \
                and price <= self.retest_high * (1 - fail_drop):
            self.state = "failed"
            self.failed_ts = ts
            return "failed"
        return None


# ---------------------------------------------------------------------- weakness after a new HOD
@dataclass
class Weakness:
    """Window from the HOD print: >= 10 s and >= 20 trades, capped at 5 min; sell volume >= 60% of the
    window's volume; >= 2 consecutive lower 5-sec highs below the reference high. [PLACEHOLDER numbers]"""
    start: float | None = None
    high: Decimal | None = None
    buy: int = 0
    sell: int = 0
    other: int = 0
    trades: int = 0
    highs: list = field(default_factory=list)       # completed 5-sec highs in the window
    confirmed: bool = False
    confirmed_ts: float | None = None
    expired: bool = False

    def reset(self, ts: float, high: Decimal) -> None:
        self.start, self.high = ts, high
        self.buy = self.sell = self.other = self.trades = 0
        self.highs = []
        self.confirmed, self.confirmed_ts, self.expired = False, None, False

    def on_trade(self, ts: float, size: int, side: str, cfg=None) -> None:
        if self.start is None or self.expired or self.confirmed:
            return
        if ts - self.start > float(_c(cfg, "weakness_max_s", 300)):
            self.expired = True
            return
        self.trades += 1
        if side == "buy":
            self.buy += size
        elif side == "sell":
            self.sell += size
        else:
            self.other += size
        self._check(ts, cfg)

    def on_5s(self, bar, ts: float, cfg=None) -> None:
        if self.start is None or self.expired or self.confirmed or bar.t < int(self.start) - int(self.start) % 5:
            return
        self.highs.append(bar.h)
        self._check(ts, cfg)

    @property
    def sell_share(self) -> float | None:
        tot = self.buy + self.sell + self.other
        return None if tot == 0 else self.sell / tot

    def lower_highs(self, n: int) -> bool:
        hs = self.highs
        if len(hs) < n + 1:
            return False
        tail = hs[-(n + 1):]
        return all(tail[i + 1] < tail[i] for i in range(n)) and all(x < self.high for x in tail[1:])

    def _check(self, ts: float, cfg) -> None:
        if ts - self.start < float(_c(cfg, "weakness_min_s", 10)) or self.trades < _c(cfg, "weakness_min_trades", 20):
            return
        sh = self.sell_share
        if sh is not None and sh >= float(_c(cfg, "weakness_sell_share", "0.60")) \
                and self.lower_highs(_c(cfg, "weakness_lower_highs", 2)):
            self.confirmed, self.confirmed_ts = True, ts


# ---------------------------------------------------------------------- per-ticker hub
class MicroSignals:
    """Fed by TickerState with every trade and completed bar. Reads: front_side, parabolic, weakness."""

    def __init__(self, cfg=None):
        self.cfg = cfg
        self.test = HodTest()
        self.test.reset(None)
        self.weak = Weakness()
        self.ref_high: Decimal | None = None
        self.events: list[tuple[float, str, dict]] = []     # (ts, kind, detail) for the signal log

    def _p(self, key, default):
        return _c(self.cfg, key, default)

    def on_trade(self, ts: float, price: Decimal, size: int, side: str, ref_high: Decimal | None) -> None:
        if ref_high != self.ref_high:
            new_high = ref_high is not None and (self.ref_high is None or ref_high > self.ref_high)
            self.ref_high = ref_high
            self.test.reset(ref_high)
            if new_high:
                self.weak.reset(ts, ref_high)
                self.events.append((ts, "new_high", {"price": str(ref_high)}))
        r = self.test.on_trade(ts, price, self._p("hod_test_pullback", "0.03"), self._p("hod_test_near", "0.01"),
                               self._p("hod_test_fail_drop", "0.01"))
        if r == "retest":
            self.events.append((ts, "hod_retest", {"high": str(self.ref_high), "price": str(price)}))
        if self.test.check_drop(price, self._p("hod_test_fail_drop", "0.01"), ts) == "failed":
            self.events.append((ts, "hod_test_failed", {"high": str(self.ref_high), "retest": str(self.test.retest_high)}))
        was = self.weak.confirmed
        self.weak.on_trade(ts, size, side, self.cfg)
        if self.weak.confirmed and not was:
            self.events.append((ts, "weakness", {"sell_share": round(self.weak.sell_share or 0, 2)}))

    def on_bar(self, tf: str, bar, price: Decimal, ts: float) -> None:
        if tf == "1m":
            self.test.on_1m(bar)
        elif tf == "5s":
            if self.test.on_5s(bar, price, self._p("hod_test_fail_drop", "0.01"), ts) == "failed":
                self.events.append((ts, "hod_test_failed", {"high": str(self.ref_high),
                                                            "retest": str(self.test.retest_high)}))
            was = self.weak.confirmed
            self.weak.on_5s(bar, ts, self.cfg)
            if self.weak.confirmed and not was:
                self.events.append((ts, "weakness", {"sell_share": round(self.weak.sell_share or 0, 2)}))

    @property
    def back_side(self) -> bool:
        return self.test.state == "failed"

    def drain(self) -> list:
        ev, self.events = self.events, []
        return ev

    def snapshot(self) -> dict:
        w = self.weak
        return {"side": "back" if self.back_side else "front", "hod_test": self.test.state,
                "retest_high": None if self.test.retest_high is None else float(self.test.retest_high),
                "weakness": w.confirmed, "weakness_expired": w.expired,
                "sell_share": None if w.sell_share is None else round(w.sell_share, 2),
                "weak_trades": w.trades}
