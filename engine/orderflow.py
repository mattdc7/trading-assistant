"""Order-flow values built from trades and quotes (SPEC §9).

Every trade is classified against the quote in force when it printed:
- at or above the ask: buy; at or below the bid: sell
- between them: nearer side wins (tick rule on a tie: up from the last trade = buy, down = sell)

From that the tracker keeps, per ticker:
- buy and sell volume, delta (buy - sell) and cumulative delta since the session anchor
- per-second bars (1 s) with buy/sell volume and the per-second quote imbalance
- volume at each price (today) and the TPO count (how many 1-min periods traded at each price)
- imbalance: sell (or buy) share of recent volume
- absorption: heavy one-sided volume without price moving past a level

These are signals, not drawings (Footprint and TPO charts stay in other tools).
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal

from .models import D, Quote


@dataclass
class FlowBar:
    """A bar of `seconds` with order-flow fields (what the recorder stores permanently, SPEC §12)."""
    t: int
    o: Decimal
    h: Decimal
    l: Decimal
    c: Decimal
    v: int = 0
    buy: int = 0
    sell: int = 0
    qimb_sum: float = 0.0          # sum of per-quote imbalance readings in the bar
    qimb_n: int = 0

    @property
    def delta(self) -> int:
        return self.buy - self.sell

    @property
    def qimb(self) -> float | None:
        """Average quote imbalance, (bid size - ask size) / (bid size + ask size): +1 all bids, -1 all asks."""
        return self.qimb_sum / self.qimb_n if self.qimb_n else None

    def to_row(self) -> tuple:
        return (self.t, str(self.o), str(self.h), str(self.l), str(self.c), self.v, self.buy, self.sell,
                self.delta, None if self.qimb is None else round(self.qimb, 4))


class FlowBars:
    def __init__(self, seconds: int, keep: int = 2000):
        self.seconds = seconds
        self.keep = keep
        self.bars: deque[FlowBar] = deque(maxlen=keep)
        self.current: FlowBar | None = None

    def _roll(self, ts: float, price: Decimal) -> FlowBar | None:
        start = int(ts) - int(ts) % self.seconds
        done = None
        if self.current is None or start > self.current.t:
            if self.current is not None:
                self.bars.append(self.current)
                done = self.current
            self.current = FlowBar(start, price, price, price, price)
        return done

    def on_trade(self, ts: float, price: Decimal, size: int, side: str) -> FlowBar | None:
        done = self._roll(ts, price)
        b = self.current
        b.h, b.l, b.c = max(b.h, price), min(b.l, price), price
        b.v += size
        if side == "buy":
            b.buy += size
        elif side == "sell":
            b.sell += size
        return done

    def on_qimb(self, ts: float, value: float) -> None:
        if self.current is not None and int(ts) - int(ts) % self.seconds == self.current.t:
            self.current.qimb_sum += value
            self.current.qimb_n += 1


def classify(price: Decimal, q: Quote | None, last: Decimal | None) -> str:
    """'buy', 'sell' or '' (unknown) against the quote in force."""
    if q is not None and q.bid > 0 and q.ask >= q.bid:
        if price >= q.ask:
            return "buy"
        if price <= q.bid:
            return "sell"
        mid = (q.bid + q.ask) / 2
        if price > mid:
            return "buy"
        if price < mid:
            return "sell"
    if last is not None:
        if price > last:
            return "buy"
        if price < last:
            return "sell"
    return ""


class OrderFlow:
    def __init__(self, keep_trades: int = 4000):
        self.quote: Quote | None = None
        self.last: Decimal | None = None
        self.trades: deque = deque(maxlen=keep_trades)     # (ts, price, size, side)
        self.sec = FlowBars(1, keep=3600)
        self.b5 = FlowBars(5, keep=2000)
        self.m1 = FlowBars(60, keep=1500)
        self.cum_delta = 0
        self.cum_series: deque = deque(maxlen=4000)       # (ts, cum_delta) once per second
        self.vap: dict[Decimal, list[int]] = defaultdict(lambda: [0, 0])   # price -> [buy, sell]
        self.tpo: dict[Decimal, set] = defaultdict(set)   # price -> set of 1-min periods
        self.anchor = None
        self.completed: list[tuple[str, FlowBar]] = []
        self.last_qimb: float | None = None
        # footprint: 1-min bar start -> price -> [bought at ask, sold at bid, between] (trader request 2026-12-21)
        self.fp: dict[int, dict[Decimal, list[int]]] = {}
        self.fp_keep = 1500

    def reset_session(self, anchor) -> None:
        """Cumulative delta restarts with the VWAP anchor (4:00, 9:30, 16:00, 20:00)."""
        self.anchor = anchor
        self.cum_delta = 0

    def on_quote(self, q: Quote) -> None:
        self.quote = q
        bs, as_ = getattr(q, "bid_size", 0) or 0, getattr(q, "ask_size", 0) or 0
        if bs + as_ > 0:
            v = (bs - as_) / (bs + as_)
            self.last_qimb = v
            for fb in (self.sec, self.b5, self.m1):
                fb.on_qimb(q.ts, v)

    def on_trade(self, ts: float, price, size: int) -> str:
        price = D(price)
        side = classify(price, self.quote, self.last)
        self.last = price
        self.trades.append((ts, price, int(size), side))
        if side == "buy":
            self.cum_delta += size
            self.vap[price][0] += size
        elif side == "sell":
            self.cum_delta -= size
            self.vap[price][1] += size
        self.tpo[price].add(int(ts) // 60)
        t = int(ts) - int(ts) % 60
        cell = self.fp.setdefault(t, {}).setdefault(price, [0, 0, 0])
        cell[0 if side == "buy" else 1 if side == "sell" else 2] += int(size)
        if len(self.fp) > self.fp_keep:
            del self.fp[next(iter(self.fp))]
        self.completed = []
        for name, fb in (("1s", self.sec), ("5s", self.b5), ("1m", self.m1)):
            done = fb.on_trade(ts, price, int(size), side)
            if fb.current.qimb_n == 0 and self.last_qimb is not None:
                fb.current.qimb_sum, fb.current.qimb_n = self.last_qimb, 1    # the quote in force when the bar opened
            if done is not None:
                self.completed.append((name, done))
                if name == "1s":
                    self.cum_series.append((done.t, self.cum_delta))
        return side

    # ------------------------------------------------------------------ readings
    def window(self, since: float) -> tuple[int, int, int]:
        """(buy, sell, trade count) since `since`."""
        buy = sell = n = 0
        for ts, _p, size, side in reversed(self.trades):
            if ts < since:
                break
            n += 1
            if side == "buy":
                buy += size
            elif side == "sell":
                sell += size
        return buy, sell, n

    def delta_over(self, now: float, seconds: float) -> int:
        b, s, _ = self.window(now - seconds)
        return b - s

    def imbalance(self, now: float, seconds: float = 60) -> float | None:
        """Sell share minus buy share of classified volume in the window (-1..+1, + = selling)."""
        b, s, _ = self.window(now - seconds)
        return None if b + s == 0 else (s - b) / (b + s)

    def absorption(self, now: float, seconds: float = 60, min_share: float = 0.65,
                   max_move: Decimal = D("0.005")) -> str | None:
        """'sell absorbed' when at least min_share of the window's volume was selling but price held within
        max_move (fraction) of where the window began; 'buy absorbed' the other way. [PLACEHOLDER numbers]"""
        start = None
        b = s = 0
        for ts, p, size, side in reversed(self.trades):
            if ts < now - seconds:
                break
            start = p
            if side == "buy":
                b += size
            elif side == "sell":
                s += size
        if start is None or self.last is None or b + s == 0:
            return None
        move = (self.last - start) / start
        if s / (b + s) >= min_share and move >= -max_move:
            return "sell absorbed"
        if b / (b + s) >= min_share and move <= max_move:
            return "buy absorbed"
        return None

    def point_of_control(self) -> Decimal | None:
        if not self.vap:
            return None
        return max(self.vap.items(), key=lambda kv: kv[1][0] + kv[1][1])[0]

    def tpo_profile(self) -> list[tuple[float, int]]:
        return sorted(((float(p), len(v)) for p, v in self.tpo.items()), reverse=True)

    def summary(self, now: float) -> dict:
        imb = self.imbalance(now)
        return {"cum_delta": self.cum_delta, "delta_1m": self.delta_over(now, 60),
                "delta_5m": self.delta_over(now, 300),
                "imbalance_1m": None if imb is None else round(imb, 2),
                "absorption": self.absorption(now),
                "poc": None if self.point_of_control() is None else float(self.point_of_control())}


def footprint_rows(cells: dict) -> list[list]:
    """[[price, buy, sell, other], ...] lowest price first, for the UI."""
    return [[float(p), v[0], v[1], v[2]] for p, v in sorted(cells.items())]
