"""Phases 4-5 glue: recording, macro alerts, news and catalysts, SEC filings and dilution, mover scoring.

Intel hooks into the engine and the mover tracker. Blocking network work (SEC, Alpaca) runs in worker threads
from the app's loops; everything here that the trading loop calls is in-memory and quick.
"""
from __future__ import annotations

import datetime as dt
import logging
import time
from decimal import Decimal

from .catalyst import classify, keywords
from .macro import Macro
from .scoring import MoverHistory, label_day, score

log = logging.getLogger(__name__)


class Intel:
    def __init__(self, cfg, engine, tracker=None, recorder=None, history: MoverHistory | None = None,
                 filings=None, alpaca=None):
        self.cfg = cfg
        self.engine = engine
        self.tracker = tracker
        self.recorder = recorder
        self.history = history
        self.filings = filings                     # sec.FilingWatch or None (no SEC contact set)
        self.alpaca = alpaca
        self.macro = Macro(cfg)
        self.focus: list[str] = []                 # most recently focused first (set by the app)
        self.news: dict[str, list[dict]] = {}
        self.catalyst: dict[str, dict] = {}
        self.scores: dict[str, tuple[float, dict]] = {}
        self.new_filings: list[dict] = []
        self.borrow = None                         # borrow.BorrowTracker
        engine.trade_hooks.append(self.on_trade)
        engine.signal_hooks.append(self.on_signal)
        engine.intel = self

    # ------------------------------------------------------------------ live hooks
    def alerting(self, sym: str) -> bool:
        return sym in self.engine.trades or sym in self.focus[:1]

    def on_signal(self, sym: str, ts: float, kind: str, detail: dict) -> None:
        if self.tracker is not None:
            self.tracker.log_signal(sym, ts, kind, detail)

    def on_trade(self, sym: str, ts: float, price) -> None:
        m = self.engine._m(sym)
        if not any(tf == "1m" for tf, _ in m.completed):
            return
        today = [b for b in m.bars_1m.bars[-120:] if m.day is None or self.engine.clock.to_et(b.t).date() == m.day]
        flow = list(m.flow.m1.bars)[-60:]
        text = self.macro.on_bar(sym, ts, today, flow, m.vwap, m.micro.back_side and m.micro.test.failed_ts is not None
                                 and ts - m.micro.test.failed_ts < 120)
        for d, reason in self.macro.latest.get(sym, []):
            self.on_signal(sym, ts, "macro", {"direction": d, "reason": reason})
        if text and self.alerting(sym):
            self.engine.alert("warn" if sym in self.engine.trades else "info", sym, text)

    # ------------------------------------------------------------------ news and catalysts (worker thread)
    def refresh_news(self, symbols: list[str]) -> None:
        if self.alpaca is None or not self.alpaca.enabled or not symbols:
            return
        start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)
        try:
            items = self.alpaca.news(symbols, start)
        except Exception:  # noqa: BLE001
            log.exception("news refresh failed")
            return
        by: dict[str, list[dict]] = {s: [] for s in symbols}
        for n in items:
            for s in n.get("symbols") or []:
                if s in by:
                    by[s].append({"headline": n.get("headline", ""), "created_at": n.get("created_at"),
                                  "source": n.get("source"), "url": n.get("url")})
        for s, lst in by.items():
            old = {x["headline"] for x in self.news.get(s, [])}
            self.news[s] = lst
            fresh = [x for x in lst if x["headline"] not in old]
            if old and fresh and self.alerting(s):
                self.engine.alert("info", s, f"news: {fresh[0]['headline'][:140]}")
            self.catalyst[s] = classify([x["headline"] for x in lst])

    def sympathy(self, sym: str) -> bool:
        """Today's movers in the same SEC industry code, or sharing catalyst keywords (rough, SPEC §11)."""
        if self.tracker is None:
            return False
        movers = [w for w in self.tracker.watched.values() if w.mover_since and w.symbol != sym]
        if not movers:
            return False
        sic = self._sic(sym)
        kw = keywords([x["headline"] for x in self.news.get(sym, [])])
        for w in movers:
            if sic and sic == self._sic(w.symbol):
                return True
            if kw and len(kw & keywords([x["headline"] for x in self.news.get(w.symbol, [])])) >= 2:
                return True
        return False

    def _sic(self, sym: str):
        if self.filings is None:
            return None
        return (self.filings.info.get(sym) or {}).get("sic")

    # ------------------------------------------------------------------ SEC (worker thread)
    def poll_filings(self, symbols: list[str]) -> list[dict]:
        if self.filings is None or not self.filings.client.enabled:
            return []
        prices = {s: (None if self.engine._m(s).last is None else float(self.engine._m(s).last)) for s in symbols}
        new = self.filings.poll(symbols, prices)
        self.new_filings = (self.new_filings + new)[-50:]
        if self.recorder is not None:
            day = self.engine.clock.to_et(self.engine.now()).date().isoformat()
            for s in symbols:
                rep = self.filings.reports.get(s)
                if rep is not None and rep.shares_out:
                    self.recorder.w.put("INSERT OR REPLACE INTO shares VALUES (?,?,?,?,?)",
                                        (day, s, rep.shares_out, rep.shares_out, "SEC dei shares outstanding (float proxy)"))
        return new

    # ------------------------------------------------------------------ scoring
    def features(self, sym: str) -> dict:
        e = self.engine
        m = e._m(sym)
        now = e.now()
        f = lambda x: None if x is None else float(x)
        last = f(m.last)
        rep = self.filings.reports.get(sym) if self.filings is not None else None
        shares = rep.shares_out if rep is not None else None
        vol = sum(t[2] for t in m.flow.trades) if m.flow.trades else None
        bars = [b for b in m.bars_1m.bars if m.day is None or e.clock.to_et(b.t).date() == m.day]
        if bars:
            vol = sum(b.v for b in bars) + (m.bars_1m.current.v if m.bars_1m.current else 0)
        dvol = sum(float(b.c) * b.v for b in bars) if bars else None
        run = m.run_info() or {}
        et = e.clock.to_et(now)
        minutes = (et.hour * 60 + et.minute) - (9 * 60 + 30)
        earn = None
        if rep is not None and rep.next_earnings_est:
            earn = (dt.date.fromisoformat(rep.next_earnings_est) - et.date()).days
        prev_high = float(m.daily[-1]["high"]) if m.daily else None
        cat = self.catalyst.get(sym, {}).get("primary")
        sym_flag = self.sympathy(sym)
        if sym_flag and cat in (None, "no identifiable news"):
            cat = "sympathy move"
        return {"pct_up": f(m.pct_up_on_day), "price": last, "shares_out": shares,
                "turnover": (vol / shares) if vol and shares else None,
                "mcap": (last * shares) if last and shares else None, "volume": vol, "dollar_volume": dvol,
                "run_day": run.get("day"), "run_pct": run.get("run_pct"), "retrace": run.get("retrace"),
                "ext_vwap": (last / float(m.vwap) - 1) if last and m.vwap else None, "minutes": minutes,
                "dilution": rep.score if rep is not None else None, "earnings_days": earn,
                "catalyst": cat, "session": m.session.value if m.session else None, "sympathy": sym_flag,
                "prev_close": f(m.prev_close), "prev_high": prev_high}

    def score(self, sym: str, max_age: float = 30.0) -> dict | None:
        if self.history is None:
            return None
        cached = self.scores.get(sym)
        now = time.time()
        if cached and now - cached[0] < max_age:
            return cached[1]
        day = self.engine.clock.to_et(self.engine.now()).date().isoformat()
        past = self.history.labelled(before_day=day)
        sc = score(self.features(sym), past).to_json()
        self.scores[sym] = (now, sc)
        return sc

    def record_mover_features(self) -> None:
        """Save each mover's features (first time it is a mover today; refreshed while it runs)."""
        if self.history is None or self.tracker is None:
            return
        day = self.engine.clock.to_et(self.engine.now()).date().isoformat()
        for w in self.tracker.watched.values():
            if w.mover_since:
                feats = self.features(w.symbol)
                old = self.history.features(day, w.symbol)
                if old is None:
                    self.history.save_features(day, w.symbol, feats)
                elif old.get("prev_close") is None and feats.get("prev_close") is not None:
                    self.history.save_features(day, w.symbol, {**old, "prev_close": feats["prev_close"],
                                                               "prev_high": feats["prev_high"]})

    def label_past_days(self, bars_for) -> int:
        """Outcome labels for past mover days that don't have them yet. bars_for(day, symbol) -> [(t,o,h,l,c,v)]."""
        if self.history is None:
            return 0
        clock = self.engine.clock
        today = clock.to_et(self.engine.now()).date().isoformat()
        n = 0
        for day, sym in self.history.unlabelled_days(today):
            feats = self.history.features(day, sym) or {}
            pc = feats.get("prev_close")
            bars = bars_for(day, sym)
            if not bars or not pc:
                continue
            d = dt.date.fromisoformat(day)
            from .sessions import ET
            pm_end = dt.datetime.combine(d, dt.time(9, 30), ET).timestamp()
            reg_end = dt.datetime.combine(d, dt.time(16, 0), ET).timestamp()
            self.history.save_outcome(day, sym, label_day(bars, float(pc), feats.get("prev_high"), pm_end, reg_end))
            n += 1
        return n

    # ------------------------------------------------------------------ UI
    def snapshot(self, sym: str) -> dict:
        rep = self.filings.reports.get(sym) if self.filings is not None else None
        fl = self.filings.filings.get(sym, [])[:4] if self.filings is not None else []
        cat = self.catalyst.get(sym)
        sc = None
        try:
            sc = self.score(sym)
        except Exception:  # noqa: BLE001 - scoring must never break the snapshot
            log.exception("scoring failed for %s", sym)
        return {"catalyst": None if cat is None else cat["primary"],
                "news": [x["headline"] for x in self.news.get(sym, [])[:3]],
                "dilution": None if rep is None else {"score": rep.score, "summary": rep.summary,
                                                      "confidence": rep.confidence, "by_type": rep.by_type},
                "filings": [f.to_json() for f in fl],
                "sec": "on" if self.filings is not None and self.filings.client.enabled else "off: set sec.user_agent",
                "macro": [r for _d, r in self.macro.latest.get(sym, [])],
                "demo": bool(getattr(self, "demo_history", False)),
                "borrow": self.borrow.snapshot(sym) if self.borrow is not None else None,
                "score": sc}


def market_bars_for(mover_store, recorder_writer=None):
    """bars_for(day, symbol) reading stored 1-min bars (mover tracker's, then Alpaca backfill)."""
    from .sessions import ET

    def _f(day: str, sym: str) -> list[tuple]:
        d = dt.date.fromisoformat(day)
        a = dt.datetime.combine(d, dt.time(4, 0), ET).timestamp()
        b = dt.datetime.combine(d, dt.time(20, 0), ET).timestamp()
        rows = []
        if recorder_writer is not None:
            rows = recorder_writer.query("SELECT t,o,h,l,c,v FROM hist_bars WHERE symbol=? AND tf='1m' AND t>=? AND t<?",
                                         (sym, a, b))
        if not rows and mover_store is not None:
            rows = mover_store.db.execute("SELECT t,o,h,l,c,v FROM bars WHERE symbol=? AND tf='1m' AND t>=? AND t<?",
                                          (sym, a, b)).fetchall()
        return [(int(t), float(Decimal(str(o))), float(Decimal(str(h))), float(Decimal(str(l))), float(Decimal(str(c))), int(v))
                for t, o, h, l, c, v in rows]
    return _f
