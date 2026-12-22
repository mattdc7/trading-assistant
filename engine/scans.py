"""Saved scans (trader request 2026-12-21): named, adjustable criteria, results kept by date.

A scan finds stocks that met its criteria at any time today, not only the ones up right now, so it also works
when the app is opened after hours:

* candidates: several IBKR scanner lists (top % gainers, top gainers since the open, hot by volume, most active,
  after-hours gainers, opening gap), every mover the app recorded today, and, when Alpaca keys are set, every
  active US stock from Alpaca's daily bars (a true whole-market pass);
* each candidate's day (previous close, open, high, last, volume) comes from one IBKR snapshot, and the scan's
  rule is applied to it.

Kinds of rule:
    day_high    high of the day vs the previous close   ("up 30% at any time today")
    now         last price vs the previous close
    open_close  close vs today's open (the last price until 16:00 ET)  ("closed up 20% from the open")

Definitions live in data/scans.json (edited from the app); results in data/scans.sqlite, one set per day.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import re
import sqlite3
from pathlib import Path

log = logging.getLogger(__name__)

KINDS = {
    "day_high": "High of the day vs the previous close",
    "now": "Last price vs the previous close",
    "open_close": "Close vs today's open (last price until 4:00 PM ET)",
}
# editable fields: name -> (label, kind of value). Zero means "no limit".
FIELDS = {
    "min_pct": ("Minimum % up", "pct"),
    "watch_pct": ("Start watching live at % up", "pct"),
    "min_price": ("Minimum price $", "num"),
    "max_price": ("Maximum price $", "num"),
    "min_volume": ("Minimum volume (shares today)", "num"),
    "min_dollar_volume": ("Minimum $ volume today", "num"),
    "after_close": ("Run again after the close (4:05 PM ET)", "bool"),
}
DEFAULTS = [
    {"id": "intraday", "name": "Intraday movers: up 30%+ from previous close at any time today",
     "kind": "day_high", "min_pct": 0.30, "watch_pct": 0.15, "min_price": 0, "max_price": 0, "min_volume": 0,
     "min_dollar_volume": 0, "after_close": True, "live": True},
    {"id": "nextday", "name": "Next-day prep: closed up 20%+ from today's open",
     "kind": "open_close", "min_pct": 0.20, "min_price": 0, "max_price": 0, "min_volume": 0,
     "min_dollar_volume": 0, "after_close": True},
]
# IBKR scanner lists pooled for candidates. A stock that ran early and faded usually stays on the volume lists.
IBKR_CODES = ["TOP_PERC_GAIN", "TOP_OPEN_PERC_GAIN", "HOT_BY_VOLUME", "MOST_ACTIVE", "TOP_AFTER_HOURS_PERC_GAIN",
              "HIGH_OPEN_GAP"]


def _num(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def clean(d: dict, existing_ids: set[str]) -> dict:
    """Validate a scan definition from the app."""
    name = str(d.get("name") or "").strip()[:90]
    if not name:
        raise ValueError("a scan needs a name")
    kind = str(d.get("kind") or "")
    if kind not in KINDS:
        raise ValueError(f"unknown kind of scan: {kind!r}")
    sid = str(d.get("id") or "").strip()
    if not sid:
        base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:24] or "scan"
        sid, n = base, 2
        while sid in existing_ids:
            sid, n = f"{base}_{n}", n + 1
    elif not re.fullmatch(r"[a-z0-9_]{1,32}", sid):
        raise ValueError("bad scan id")
    out = {"id": sid, "name": name, "kind": kind}
    for k, (label, t) in FIELDS.items():
        if k not in d:
            continue
        if t == "bool":
            out[k] = bool(d[k])
            continue
        v = _num(d[k])
        if v is None or v < 0:
            raise ValueError(f"{label}: needs a number of 0 or more")
        if t == "pct" and v > 20:
            raise ValueError(f"{label}: give it as a fraction (0.30 = 30%)")
        out[k] = v
    if out.get("max_price") and out.get("min_price") and out["max_price"] < out["min_price"]:
        raise ValueError("maximum price is below the minimum price")
    if d.get("live"):
        out["live"] = True
    return out


def evaluate(scan: dict, q: dict) -> dict | None:
    """One candidate against one scan. q: prev_close, open, high, last, volume (and close_rth after 16:00)."""
    pc, op, hi, last, vol = (_num(q.get(k)) for k in ("prev_close", "open", "high", "last", "volume"))
    if not last or last <= 0:
        return None
    close = _num(q.get("close_rth")) or last
    row = {"symbol": q["symbol"], "delayed": bool(q.get("delayed")), "last": last, "prev_close": pc, "open": op, "high": hi, "volume": vol,
           "pct_now": (last / pc - 1) if pc else None,
           "pct_high": (hi / pc - 1) if (pc and hi) else None,
           "pct_open_close": (close / op - 1) if op else None,
           "dollar_volume": (vol or 0) * last}
    metric = {"day_high": row["pct_high"], "now": row["pct_now"], "open_close": row["pct_open_close"]}[scan["kind"]]
    if metric is None or metric < float(scan.get("min_pct") or 0):
        return None
    if scan.get("min_price") and last < scan["min_price"]:
        return None
    if scan.get("max_price") and last > scan["max_price"]:
        return None
    if scan.get("min_volume") and (vol or 0) < scan["min_volume"]:
        return None
    if scan.get("min_dollar_volume") and row["dollar_volume"] < scan["min_dollar_volume"]:
        return None
    row["metric"] = metric
    return row


class ScanBook:
    """Definitions (JSON, editable) and results by day (SQLite)."""

    def __init__(self, defs_path: str | Path = "data/scans.json", db_path: str | Path = "data/scans.sqlite"):
        self.defs_path = Path(defs_path)
        self.defs: list[dict] = []
        self.load()
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(db_path), isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS results (day TEXT, scan_id TEXT, symbol TEXT, ran_at REAL,
                           row TEXT, PRIMARY KEY (day, scan_id, symbol))""")
        self.db.execute("CREATE TABLE IF NOT EXISTS runs (day TEXT, scan_id TEXT, ran_at REAL, candidates INTEGER, "
                        "error TEXT, PRIMARY KEY (day, scan_id))")

    def load(self) -> None:
        try:
            self.defs = json.loads(self.defs_path.read_text())
        except FileNotFoundError:
            self.defs = [dict(d) for d in DEFAULTS]
            self._write()
        except Exception:  # noqa: BLE001 - a broken file falls back to the defaults, kept aside
            log.exception("scans.json unreadable: using the default scans")
            self.defs_path.rename(self.defs_path.with_suffix(".broken.json"))
            self.defs = [dict(d) for d in DEFAULTS]
            self._write()

    def _write(self) -> None:
        self.defs_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.defs_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.defs, indent=2))
        tmp.replace(self.defs_path)

    def get(self, sid: str) -> dict | None:
        return next((d for d in self.defs if d["id"] == sid), None)

    def save(self, d: dict) -> dict:
        old = self.get(str(d.get("id") or ""))
        s = clean({**(old or {}), **d}, {x["id"] for x in self.defs})
        if old is not None and "name" not in d and old.get("min_pct") != s.get("min_pct"):
            # keep the label honest: "up 30%+" becomes "up 40%+" when only the % changed
            s["name"] = s["name"].replace(f"{round(old['min_pct'] * 100)}%", f"{round(s['min_pct'] * 100)}%", 1)
        if old is not None:
            if old.get("live"):
                s["live"] = True
            self.defs[self.defs.index(old)] = s
        else:
            s.pop("live", None)
            self.defs.append(s)
        self._write()
        return s

    def delete(self, sid: str) -> None:
        d = self.get(sid)
        if d is None:
            raise ValueError("no such scan")
        if d.get("live"):
            raise ValueError("the live movers scan drives the app's mover alerts; edit it instead of deleting it")
        self.defs.remove(d)
        self._write()

    def record(self, day: str, sid: str, rows: list[dict], ran_at: float, candidates: int, error: str | None) -> None:
        with self.db:
            if rows or not error or not candidates:        # a run that got no prices keeps the last good results
                self.db.execute("DELETE FROM results WHERE day=? AND scan_id=?", (day, sid))
            for r in rows:
                self.db.execute("INSERT OR REPLACE INTO results VALUES (?,?,?,?,?)",
                                (day, sid, r["symbol"], ran_at, json.dumps(r)))
            self.db.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?)", (day, sid, ran_at, candidates, error))

    def results(self, day: str, sid: str) -> dict:
        rows = [json.loads(r[0]) for r in self.db.execute(
            "SELECT row FROM results WHERE day=? AND scan_id=?", (day, sid))]
        rows.sort(key=lambda r: -(r.get("metric") or 0))
        run = self.db.execute("SELECT ran_at, candidates, error FROM runs WHERE day=? AND scan_id=?", (day, sid)).fetchone()
        return {"day": day, "scan_id": sid, "rows": rows, "ran_at": run[0] if run else None,
                "candidates": run[1] if run else 0, "error": run[2] if run else None}

    def days(self, sid: str, limit: int = 60) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT day FROM runs WHERE scan_id=? ORDER BY day DESC LIMIT ?",
                                              (sid, limit))]


class ScanRunner:
    """Runs saved scans against a source: at start, every few minutes, after the close and on demand."""

    def __init__(self, book: ScanBook, source, clock, now, recorded=lambda day: [], cfg_movers=None):
        self.book, self.source, self.clock, self.now = book, source, clock, now
        self.recorded = recorded                           # day -> symbols the app recorded as movers
        self.cfg_movers = cfg_movers
        self.running: set[str] = set()
        self.apply_live()

    def day(self) -> str:
        return self.clock.to_et(self.now()).date().isoformat()

    def apply_live(self) -> None:
        """The live scan's thresholds drive the mover tracker (watch at +15%, mover at +30%)."""
        live = next((d for d in self.book.defs if d.get("live")), None)
        if live is None or self.cfg_movers is None:
            return
        self.cfg_movers["mover_pct"] = live.get("min_pct", self.cfg_movers.get("mover_pct"))
        if live.get("watch_pct"):
            self.cfg_movers["watch_pct"] = live["watch_pct"]

    def start(self, sid: str | None = None) -> None:
        asyncio.get_running_loop().create_task(self.run(sid))

    async def run(self, sid: str | None = None) -> None:
        for scan in list(self.book.defs):
            if sid is not None and scan["id"] != sid:
                continue
            if scan["id"] in self.running:
                continue
            self.running.add(scan["id"])
            day, err, rows, cands, quotes = self.day(), None, [], 0, []
            try:
                syms = set(await self.source.candidates(scan)) | set(self.recorded(day))
                cands = len(syms)
                quotes = await self.source.quotes(sorted(syms))
                after_close = self.clock.to_et(self.now()).time() >= dt.time(16, 0)
                for q in quotes:
                    if scan["kind"] == "open_close" and after_close:
                        loose = evaluate({**scan, "min_pct": max(0.0, float(scan.get("min_pct") or 0) - 0.15)}, q)
                        if loose is None:
                            continue
                        if not q.get("close_rth"):
                            q = {**q, "close_rth": await self.source.rth_close(q["symbol"])}
                    r = evaluate(scan, q)
                    if r is not None:
                        rows.append(r)
                # say why when nothing comes back, instead of a bare "nothing met this scan"
                priced = [q for q in quotes if q.get("last") and (q.get("prev_close") or q.get("open"))]
                if cands and len(priced) < cands / 2:
                    err = (f"IBKR sent no prices for {cands - len(priced)} of {cands} tickers: the account has no "
                           "market data subscription for them (results below are only the ones with prices)")
                if rows and all(r.get("delayed") for r in rows):
                    err = (err + " · " if err else "") + "prices are 15-minute delayed (no real-time subscription)"
                if not rows and not cands:
                    err = "IBKR's scanner lists came back empty" + (f" ({self.source.last_errors})" if getattr(self.source, "last_errors", "") else "")
                elif not rows and not quotes:
                    err = f"no price history came back for the {cands} candidates (market data permissions?)"
                log.info("scan %s: %d candidates, %d with prices, %d passed", scan["id"], cands, len(quotes), len(rows))
            except Exception as e:  # noqa: BLE001 - a failed scan is shown, never fatal
                log.exception("scan %s failed", scan["id"])
                err = str(e)[:160]
            self.book.record(day, scan["id"], rows, self.now(), cands, err)
            self.running.discard(scan["id"])

    async def loop(self, interval_s: float = 300.0) -> None:
        """Run everything now (covers opening the app late), then every interval, and once after 16:05 ET."""
        done_after_close = None
        await self.run()
        while True:
            await asyncio.sleep(interval_s)
            et = self.clock.to_et(self.now())
            if dt.time(4, 0) <= et.time() < dt.time(16, 0):
                await self.run()
            elif et.time() >= dt.time(16, 5) and done_after_close != et.date():
                done_after_close = et.date()
                for s in self.book.defs:
                    if s.get("after_close", True):
                        await self.run(s["id"])

    def state(self, sid: str, day: str | None = None) -> dict:
        day = day or self.day()
        return {**self.book.results(day, sid), "running": sid in self.running, "days": self.book.days(sid),
                "today": self.day()}


# ---------------------------------------------------------------- sources
class IBKRScanSource:
    def __init__(self, adapter, alpaca=None, rows: int = 50):
        self.adapter, self.alpaca, self.rows = adapter, alpaca, rows
        self.last_errors = ""

    async def candidates(self, scan: dict) -> list[str]:
        out: set[str] = set()
        errors = []
        for code in IBKR_CODES:
            try:
                out |= set(await self.adapter.scan(code, self.rows, above_price=scan.get("min_price") or None,
                                                   below_price=scan.get("max_price") or None))
            except Exception as e:  # noqa: BLE001 - some lists are empty outside their session
                errors.append(f"{code}: {e}")
        if self.alpaca is not None and getattr(self.alpaca, "enabled", False):
            try:
                out |= set(await asyncio.to_thread(alpaca_whole_market, self.alpaca, scan))
            except Exception:  # noqa: BLE001
                log.exception("alpaca whole-market pass failed")
        self.last_errors = "; ".join(errors)[:200]
        if errors:
            log.warning("scanner lists failed: %s", self.last_errors)
        if not out and errors:
            raise RuntimeError(self.last_errors[:160])
        return [s for s in out if s.isalpha() and len(s) <= 5]

    async def quotes(self, symbols: list[str]) -> list[dict]:
        return await self.adapter.day_snapshots(symbols)

    async def rth_close(self, symbol: str):
        return await self.adapter.rth_close(symbol)


def alpaca_whole_market(alpaca, scan: dict) -> list[str]:
    """Every active US stock's daily bar (SIP, 15 minutes old on the free plan) -> the ones that pass a loose
    version of the scan. [VERIFY daily bars' extended-hours coverage with live keys]"""
    assets = alpaca.assets()
    pre = max(0.0, float(scan.get("min_pct") or 0) - 0.10)
    out = []
    for i in range(0, len(assets), 1000):
        bars = alpaca.daily_bars(assets[i:i + 1000], days=5)
        for sym, bs in bars.items():
            if len(bs) < 2:
                continue
            prev, today = bs[-2], bs[-1]
            q = {"symbol": sym, "prev_close": prev["c"], "open": today["o"], "high": today["h"], "last": today["c"],
                 "volume": today["v"]}
            if evaluate({**scan, "min_pct": pre, "min_volume": 0, "min_dollar_volume": 0}, q) is not None:
                out.append(sym)
    return out


class DemoScanSource:
    """Synthetic market for the demo: runners, faders and next-day candidates (made-up tickers)."""

    def __init__(self, engine, seed: int = 7):
        import random
        self.engine = engine
        rnd = random.Random(seed)
        self.book: dict[str, dict] = {}
        for i in range(28):
            sym = "DM" + "ABCDEFGHIJKLMNOPQRSTUVWXYZAB"[i] + "ABCDEFGHIJKLMNOPQRSTUVWXYZAB"[(i * 7) % 26]
            pc = round(rnd.uniform(0.6, 18), 2)
            op = round(pc * (1 + rnd.uniform(-0.05, 0.35)), 2)
            hi = round(max(op, pc) * (1 + rnd.uniform(0, 0.8)), 2)
            last = round(rnd.uniform(max(op * 0.7, pc * 0.8), hi), 2)
            self.book[sym] = {"symbol": sym, "prev_close": pc, "open": op, "high": hi, "last": last,
                              "volume": int(rnd.uniform(2e5, 4e7))}

    async def candidates(self, scan: dict) -> list[str]:
        return list(self.book) + [s for s in self.engine.markets if s not in self.book]

    async def quotes(self, symbols: list[str]) -> list[dict]:
        out = []
        for s in symbols:
            if s in self.book:
                out.append(self.book[s])
                continue
            m = self.engine._m(s)
            if m.last is None or m.prev_close is None:
                continue
            bars = m.bars_1m.bars
            hi = max([float(b.h) for b in bars] + [float(m.last)])
            out.append({"symbol": s, "prev_close": float(m.prev_close), "open": float(bars[0].o) if bars else float(m.last),
                        "high": hi, "last": float(m.last), "volume": sum(int(b.v) for b in bars)})
        return out

    async def rth_close(self, symbol: str):
        return self.book.get(symbol, {}).get("last")
