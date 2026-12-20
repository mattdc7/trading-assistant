"""Mover tracker and missed-opportunity log (SPEC §11, §12; trader request 2026-12-16).

Every ticker the scanner or watchlist finds is watched. Once it is up `movers.mover_pct` (30%) on the day at
any point, it is a mover for the rest of the day, whether or not the trader ever opens it. For every watched
ticker the app records:
- completed 5-sec and 1-min bars (SQLite table `bars`)
- a signal log: new HOD, reversion-tier touches, VWAP crosses, 50% retracement of the day's gain,
  parabolic 1-min candles, halt-band touches
- for each signal, what price did next: price and best/worst move at 1, 5, 15 and 30 minutes
  ("missed opportunity" log; `traded` says whether the trader had a position at that moment)

Alerts: a new mover, whether it closed above $3 yesterday (tight 10% halt band today), and at 15:35 the
movers whose bands double.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Callable, Protocol

from .models import ZERO, D


@dataclass
class ScanRow:
    symbol: str
    last: Decimal
    prev_close: Decimal | None


class Scanner(Protocol):
    def poll(self) -> list[ScanRow]: ...


@dataclass
class Signal:
    sid: int
    symbol: str
    ts: float
    kind: str
    price: Decimal
    detail: dict
    traded: bool
    outcomes: dict = field(default_factory=dict)     # "60s" -> {"price","max","min"}
    hi: Decimal = ZERO
    lo: Decimal = ZERO


@dataclass
class Watched:
    symbol: str
    first_seen: float
    prev_close: Decimal | None
    mover_since: float | None = None
    max_pct: Decimal = ZERO
    last_hod: Decimal | None = None
    tiers_touched: set = field(default_factory=set)
    vwap_side: int = 0
    retrace_flagged: bool = False
    band_touch_ts: float = 0.0
    last_signal: str = ""


class MoverStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS bars (symbol TEXT, tf TEXT, t INTEGER, o TEXT, h TEXT, l TEXT, c TEXT,
                                             v INTEGER, PRIMARY KEY (symbol, tf, t));
            CREATE TABLE IF NOT EXISTS movers (day TEXT, symbol TEXT, first_seen REAL, mover_since REAL,
                                               prev_close TEXT, max_pct TEXT, PRIMARY KEY (day, symbol));
            CREATE TABLE IF NOT EXISTS signals (sid INTEGER PRIMARY KEY, symbol TEXT, ts REAL, kind TEXT,
                                                price TEXT, detail TEXT, traded INTEGER, outcomes TEXT);
        """)

    def bar(self, symbol: str, tf: str, b) -> None:
        self.db.execute("INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?)",
                        (symbol, tf, b.t, str(b.o), str(b.h), str(b.l), str(b.c), b.v))

    def mover(self, day: str, w: Watched) -> None:
        self.db.execute("INSERT OR REPLACE INTO movers VALUES (?,?,?,?,?,?)",
                        (day, w.symbol, w.first_seen, w.mover_since, str(w.prev_close), str(w.max_pct)))

    def signal(self, s: Signal) -> None:
        self.db.execute("INSERT OR REPLACE INTO signals VALUES (?,?,?,?,?,?,?,?)",
                        (s.sid, s.symbol, s.ts, s.kind, str(s.price), json.dumps(s.detail, default=str),
                         int(s.traded), json.dumps(s.outcomes, default=str)))

    def next_sid(self) -> int:
        r = self.db.execute("SELECT COALESCE(MAX(sid), 0) FROM signals").fetchone()
        return int(r[0]) + 1


class MoverTracker:
    def __init__(self, cfg, engine, scanner: Scanner | None, store: MoverStore,
                 subscribe: Callable[[str], None] | None = None):
        self.cfg = cfg
        self.mc = cfg.movers
        self.engine = engine
        self.scanner = scanner
        self.store = store
        self.subscribe = subscribe or (lambda s: None)
        self.watched: dict[str, Watched] = {}
        self.open_signals: list[Signal] = []
        self.recent: list[Signal] = []
        self._sid = store.next_sid()
        self.day: dt.date | None = None
        self._doubling_alerted = False
        engine.trade_hooks.append(self.on_trade)

    # ------------------------------------------------------------ discovery
    def add_watch(self, symbol: str, prev_close=None) -> None:
        now = self.engine.now()
        if symbol in self.watched:
            if prev_close is not None and self.watched[symbol].prev_close is None:
                self.watched[symbol].prev_close = D(prev_close)
                self.engine._m(symbol).set_prev_close(D(prev_close))
            return
        if len(self.watched) >= int(self.mc.max_watched):
            return
        w = Watched(symbol, now, D(prev_close) if prev_close is not None else None)
        self.watched[symbol] = w
        self.engine._m(symbol).set_prev_close(w.prev_close)
        self.subscribe(symbol)

    def poll(self) -> None:
        self._roll()
        if self.scanner is not None:
            for row in self.scanner.poll():
                if row.prev_close and row.last / row.prev_close - 1 >= D(self.mc.watch_pct):
                    self.add_watch(row.symbol, row.prev_close)
        for sym in self.mc.watchlist:
            self.add_watch(sym)
        self._check_doubling()

    def _roll(self) -> None:
        today = self.engine.clock.to_et(self.engine.now()).date()
        if self.day != today:
            self.day = today
            self.watched.clear()
            self._doubling_alerted = False

    def _check_doubling(self) -> None:
        et = self.engine.clock.to_et(self.engine.now())
        hh, mm = str(self.cfg.halts.warn_doubling_at).split(":")
        if self._doubling_alerted or et.time() < dt.time(int(hh), int(mm)) or et.time() >= dt.time(16, 0):
            return
        self._doubling_alerted = True
        doubling = [w.symbol for w in self.watched.values() if w.mover_since and w.prev_close is not None
                    and not (w.prev_close > D(self.cfg.halts.tier_price_high)
                             and w.symbol not in list(self.cfg.halts.tier1_symbols))]
        if doubling:
            self.engine.alert("warn", None, f"halt bands double until 16:00 for: {', '.join(sorted(doubling))}")

    # ------------------------------------------------------------ per trade
    def on_trade(self, sym: str, ts: float, price: Decimal) -> None:
        w = self.watched.get(sym)
        if w is None:
            return
        m = self.engine._m(sym)
        for tf, b in getattr(m, "completed", []):
            self.store.bar(sym, tf, b)
        self._update_outcomes(sym, ts, price)
        pc = w.prev_close or m.prev_close
        if pc:
            pct = price / pc - 1
            if pct > w.max_pct:
                w.max_pct = pct
            if w.mover_since is None and pct >= D(self.mc.mover_pct):
                w.mover_since = ts
                tight = pc > D(self.cfg.halts.tier_price_high)
                self.engine.alert("info", sym, f"new mover: up {pct * 100:.0f}% (prev close {pc})"
                                  + (" · closed above $3: tight 10% halt band today" if tight else ""))
                self._signal(w, ts, "mover", price, {"pct": pct})
            self.store.mover(str(self.day), w)
        self._detect(w, m, ts, price)

    def _detect(self, w: Watched, m, ts: float, price: Decimal) -> None:
        sess = m.session
        # new high of the day (reference high), at most one log per `hod_min_gap_s`
        rh = m.reference_high
        if rh is not None and price >= rh and (w.last_hod is None or price > w.last_hod):
            if w.last_hod is not None:
                self._signal(w, ts, "new_hod", price, {"session": sess.value if sess else None},
                             gap=float(self.mc.hod_min_gap_s))
            w.last_hod = price
            w.tiers_touched = set()
        # reversion tier touches (10%..60% below the reference high), once per tier per high
        for tier, lvl in m.reversion_levels(self.cfg.charts.reversion_tiers):
            if price <= lvl and tier not in w.tiers_touched:
                w.tiers_touched.add(tier)
                self._signal(w, ts, "reversion_touch", price, {"tier": tier, "from_high": rh})
        # VWAP cross
        v = m.vwap
        if v is not None:
            side = 1 if price > v else (-1 if price < v else 0)
            if side and w.vwap_side and side != w.vwap_side:
                self._signal(w, ts, "vwap_cross_up" if side > 0 else "vwap_cross_down", price, {"vwap": v})
            if side:
                w.vwap_side = side
        # 50% retracement of the day's gain (warning only, SPEC §11)
        pc = w.prev_close or m.prev_close
        if pc and rh and rh > pc and not w.retrace_flagged and price <= pc + (rh - pc) / 2:
            w.retrace_flagged = True
            self._signal(w, ts, "retrace_50", price, {"high": rh, "prev_close": pc})
        # parabolic 1-minute candle (SPEC §2), checked on each completed 1-min bar
        bars = m.bars_1m.bars
        if any(tf == "1m" for tf, _ in getattr(m, "completed", [])) and len(bars) >= 2:
            b, prev = bars[-1], bars[-2]
            ranges = [x.h - x.l for x in bars[:-1]]
            avg = sum(ranges, ZERO) / len(ranges) if ranges else ZERO
            look = bars[-6:-3] if len(bars) >= 6 else []
            if (prev.c and b.h / prev.c - 1 >= D("0.10")) or (avg and (b.h - b.l) >= 3 * avg) or \
                    (look and look[-1].c and b.h / look[-1].c - 1 >= D("0.25")):
                self._signal(w, ts, "parabolic_1m", price, {"bar": b.t})
        # halt-band touch
        bands = m.halt_bands(ts)
        if bands is not None and (price >= bands.upper or price <= bands.lower) and ts - w.band_touch_ts > 60:
            w.band_touch_ts = ts
            self._signal(w, ts, "halt_band_touch", price, {"upper": bands.upper, "lower": bands.lower})

    def log_signal(self, sym: str, ts: float, kind: str, detail: dict) -> None:
        """Signals from other modules (micro signals, macro inputs) into the same log, outcomes tracked."""
        w = self.watched.get(sym)
        m = self.engine._m(sym)
        if w is not None and m.last is not None:
            self._signal(w, ts, kind, m.last, detail)

    def _signal(self, w: Watched, ts: float, kind: str, price: Decimal, detail: dict, gap: float = 0) -> None:
        if gap and self.recent:
            last = next((s for s in reversed(self.recent) if s.symbol == w.symbol and s.kind == kind), None)
            if last is not None and ts - last.ts < gap:
                return
        s = Signal(self._sid, w.symbol, ts, kind, price, detail, traded=w.symbol in self.engine.trades,
                   hi=price, lo=price)
        self._sid += 1
        w.last_signal = kind
        self.open_signals.append(s)
        self.recent.append(s)
        del self.recent[:-500]
        self.store.signal(s)

    def _update_outcomes(self, sym: str, ts: float, price: Decimal) -> None:
        horizons = [int(h) for h in self.mc.outcome_horizons_s]
        keep = []
        for s in self.open_signals:
            if s.symbol != sym:
                keep.append(s)
                continue
            s.hi = max(s.hi, price)
            s.lo = min(s.lo, price)
            changed = False
            for h in horizons:
                k = f"{h}s"
                if k not in s.outcomes and ts - s.ts >= h:
                    s.outcomes[k] = {"price": price, "max_up_pct": s.hi / s.price - 1,
                                     "max_down_pct": s.lo / s.price - 1}
                    changed = True
            if changed:
                self.store.signal(s)
            if len(s.outcomes) < len(horizons):
                keep.append(s)
        self.open_signals = keep

    # ------------------------------------------------------------ UI
    def snapshot(self) -> list[dict]:
        out = []
        for w in sorted(self.watched.values(), key=lambda x: -x.max_pct):
            m = self.engine._m(w.symbol)
            b = m.halt_bands(self.engine.now())
            pct = (m.last / w.prev_close - 1) if (m.last and w.prev_close) else None
            out.append({"symbol": w.symbol, "last": None if m.last is None else float(m.last),
                        "pct": None if pct is None else float(pct), "max_pct": float(w.max_pct),
                        "mover": w.mover_since is not None, "traded": w.symbol in self.engine.trades,
                        "tight_band": bool(w.prev_close and w.prev_close > D(self.cfg.halts.tier_price_high)),
                        "band": None if b is None else [float(b.lower), float(b.upper), b.pct_label],
                        "last_signal": w.last_signal})
        return out


# ---------------------------------------------------------------- simulated scanner (demo and tests)
class SimScanner:
    def __init__(self):
        self.rows: dict[str, ScanRow] = {}

    def set(self, symbol: str, last, prev_close) -> None:
        self.rows[symbol] = ScanRow(symbol, D(last), D(prev_close))

    def poll(self) -> list[ScanRow]:
        return list(self.rows.values())


# ---------------------------------------------------------------- IBKR scanner
class IBKRScanner:
    """Top % gainers from IBKR, refreshed by `refresh()` (async); `poll()` returns rows with a known prev close."""

    def __init__(self, adapter, max_rows: int = 50):
        self.adapter = adapter
        self.max_rows = max_rows
        self.candidates: list[str] = []

    async def refresh(self) -> None:
        syms = await self.adapter.scan_top_gainers(self.max_rows)
        for s in syms:
            if s not in self.candidates:
                self.adapter.subscribe(s, tick_by_tick=False)
        for s in self.candidates:
            if s not in syms:
                self.adapter.unsubscribe(s)
        self.candidates = syms

    def poll(self) -> list[ScanRow]:
        out = []
        for s in self.candidates:
            last, pc = self.adapter.last(s), self.adapter.prev_close(s)
            if last and pc:
                out.append(ScanRow(s, last, pc))
        return out
