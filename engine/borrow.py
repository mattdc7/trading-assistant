"""Short borrow tracking (trader request 2026-12-19): availability and fee sampled every few seconds once a move
has begun, recorded against time of day and price action, so patterns in when borrow is cheap or available can be
found later.

What IBKR gives (checked 2026-12-19, see README):
- Shortable shares (tick 89) and the shortable level (tick 46) stream with market data (generic tick 236).
  IBKR doesn't say how often these refresh; the app records every change so the real cadence can be measured.
- The borrow fee is not a market data tick. IBKR publishes it (with the rebate rate and shares available) in a public
  FTP file, ftp2.interactivebrokers.com, user "shortstock", no password, usa.txt. [VERIFY how often it refreshes:
  the app logs each change of the file's timestamp.]
- IBKR doesn't sell per-trade locates: it charges the daily borrow fee on shorts held overnight (whether a short
  closed the same day pays anything is unverified, SPEC §13). Per-trade locate prices exist at locate brokers
  (DAS/Cobra/CenterPoint); the table has a locate_price column for when the broker adapter can fill it.
"""
from __future__ import annotations

import ftplib
import io
import logging
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS borrow_samples (ts REAL, symbol TEXT, session TEXT, et_time TEXT, price REAL, pct_up REAL,
    pct_from_high REAL, vwap_ext REAL, shortable_shares INTEGER, shortable_level REAL, fee_rate REAL, rebate_rate REAL,
    available INTEGER, file_time TEXT, locate_price REAL);
CREATE TABLE IF NOT EXISTS borrow_changes (ts REAL, symbol TEXT, field TEXT, old TEXT, new TEXT, secs_since_last REAL);
CREATE INDEX IF NOT EXISTS borrow_samples_sym ON borrow_samples (symbol, ts);
"""


@dataclass
class FileRow:
    fee_rate: float | None          # % per year (IBKR quotes it as an annual rate)
    rebate_rate: float | None
    available: int | None


def parse_short_file(text: str) -> tuple[str | None, dict[str, FileRow]]:
    """IBKR's usa.txt: '#BOF|date|time', a '#SYM|CUR|NAME|...|REBATERATE|FEERATE|AVAILABLE|' header, rows, '#EOF'.
    Returns (file timestamp, {symbol: FileRow}). Columns are found by name, so added columns don't break it."""
    stamp, cols, out = None, None, {}
    for line in text.splitlines():
        if line.startswith("#BOF"):
            stamp = " ".join(x for x in line.split("|")[1:] if x)
            continue
        if line.startswith("#EOF"):
            break
        parts = line.split("|")
        if line.startswith("#"):
            cols = [c.strip("#").strip().upper() for c in parts]
            continue
        if not cols or len(parts) < len(cols) - 1:
            continue
        rec = dict(zip(cols, parts))

        def num(k, cast=float):
            v = (rec.get(k) or "").strip().replace(">", "")
            try:
                return cast(v)
            except ValueError:
                return None
        sym = (rec.get("SYM") or "").strip().upper()
        if sym:
            out[sym] = FileRow(num("FEERATE"), num("REBATERATE"), num("AVAILABLE", int))
    return stamp, out


def fetch_ibkr_short_file(host: str = "ftp2.interactivebrokers.com", name: str = "usa.txt", timeout: float = 30) -> str:
    buf = io.BytesIO()
    with ftplib.FTP(host, timeout=timeout) as f:
        f.login("shortstock", "")
        f.retrbinary(f"RETR {name}", buf.write)
    return buf.getvalue().decode("utf-8", "ignore")


class ShortFile:
    """Cached IBKR short-stock file, refreshed by poll() (blocking: run it in a worker thread)."""

    def __init__(self, fetch=fetch_ibkr_short_file):
        self.fetch = fetch
        self.stamp: str | None = None
        self.rows: dict[str, FileRow] = {}
        self.fetched_at: float = 0.0
        self.changes: list[tuple[float, str]] = []      # (when we saw a new file, its timestamp)

    def poll(self) -> bool:
        stamp, rows = parse_short_file(self.fetch())
        self.fetched_at = time.time()
        if rows:
            self.rows = rows
        if stamp != self.stamp:
            self.stamp = stamp
            self.changes.append((self.fetched_at, stamp or ""))
            del self.changes[:-200]
            return True
        return False

    def get(self, sym: str) -> FileRow | None:
        return self.rows.get(sym.upper())


class BorrowTracker:
    def __init__(self, cfg, engine, writer, short_file: ShortFile | None = None):
        self.cfg = cfg
        self.engine = engine
        self.w = writer
        self.file = short_file
        self.last: dict[str, dict] = {}
        self.changed_at: dict[tuple[str, str], float] = {}
        writer.db.executescript(SCHEMA)
        self.fee_model = None             # demo: callable(sym) -> FileRow

    def fee(self, sym: str) -> FileRow | None:
        if self.fee_model is not None:
            return self.fee_model(sym)
        return self.file.get(sym) if self.file is not None else None

    def sample(self, symbols) -> int:
        """One sample per symbol (call every `borrow.sample_s`)."""
        e = self.engine
        now = e.now()
        et = e.clock.to_et(now)
        n = 0
        for s in symbols:
            m = e._m(s)
            price = None if m.last is None else float(m.last)
            if price is None:
                continue
            sh = e.broker.shortable_shares(s)
            lvl = getattr(e.broker, "shortable_level", lambda _s: None)(s)
            fr = self.fee(s)
            rh = m.reference_high
            row = {"shortable_shares": sh, "shortable_level": lvl,
                   "fee_rate": None if fr is None else fr.fee_rate, "rebate_rate": None if fr is None else fr.rebate_rate,
                   "available": None if fr is None else fr.available}
            self.w.put("INSERT INTO borrow_samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                now, s, m.session.value if m.session else "", et.strftime("%H:%M:%S"), price,
                None if m.pct_up_on_day is None else float(m.pct_up_on_day),
                None if not rh else (price - float(rh)) / float(rh),
                None if m.vwap is None else price / float(m.vwap) - 1,
                sh, lvl, row["fee_rate"], row["rebate_rate"], row["available"],
                self.file.stamp if self.file is not None else None, None))
            old = self.last.get(s)
            if old is not None:
                for k, v in row.items():
                    if v != old.get(k):
                        prev = self.changed_at.get((s, k))
                        self.w.put("INSERT INTO borrow_changes VALUES (?,?,?,?,?,?)",
                                   (now, s, k, str(old.get(k)), str(v), None if prev is None else now - prev))
                        self.changed_at[(s, k)] = now
            self.last[s] = {**row, "ts": now, "price": price}
            n += 1
        return n

    def snapshot(self, sym: str) -> dict | None:
        x = self.last.get(sym)
        if x is None:
            return None
        ch = {k: self.engine.now() - t for (s, k), t in self.changed_at.items() if s == sym}
        return {**{k: v for k, v in x.items() if k != "ts"}, "file_time": self.file.stamp if self.file else None,
                "secs_since_change": {k: round(v) for k, v in ch.items()}, "demo": self.fee_model is not None}

    # ------------------------------------------------------------------ analysis
    def patterns(self, symbol: str | None = None, bucket_min: int = 30) -> dict:
        """Average fee and shortable shares by time-of-day bucket and by % up bucket, plus how often each value
        really changes (median seconds between changes)."""
        q = "SELECT et_time, pct_up, shortable_shares, fee_rate FROM borrow_samples" + (" WHERE symbol=?" if symbol else "")
        rows = self.w.query(q, (symbol,) if symbol else ())
        by_time: dict[str, list] = {}
        by_up: dict[str, list] = {}
        for t, up, sh, fee in rows:
            hh, mm = int(t[:2]), int(t[3:5])
            b = f"{hh:02d}:{(mm // bucket_min) * bucket_min:02d}"
            by_time.setdefault(b, []).append((sh, fee))
            if up is not None:
                ub = f"{int(up * 10) * 10}%+"
                by_up.setdefault(ub, []).append((sh, fee))

        def avg(lst, i):
            v = [x[i] for x in lst if x[i] is not None]
            return None if not v else round(sum(v) / len(v), 2)
        summ = lambda d: {k: {"n": len(v), "shortable_avg": avg(v, 0), "fee_avg": avg(v, 1)} for k, v in sorted(d.items())}
        ch = self.w.query("SELECT field, secs_since_last FROM borrow_changes WHERE secs_since_last IS NOT NULL"
                          + (" AND symbol=?" if symbol else ""), (symbol,) if symbol else ())
        cad: dict[str, list] = {}
        for f, secs in ch:
            cad.setdefault(f, []).append(secs)
        med = {f: sorted(v)[len(v) // 2] for f, v in cad.items()}
        return {"by_time": summ(by_time), "by_pct_up": summ(by_up), "median_secs_between_changes": med}


def overnight_cost(shares: int, price: float, fee_rate_pct: float | None) -> float | None:
    """IBKR borrow fee for holding a short one night: value x annual rate / 360 (IBKR rounds the value up; SPEC §13)."""
    if fee_rate_pct is None or not shares or not price:
        return None
    import math
    value = math.ceil(shares * price * 1.02)            # 102% of the price, rounded up to a whole dollar
    return value * fee_rate_pct / 100 / 360


def demo_fee_model(engine):
    """Demo only: fee rises and availability falls as the stock runs (synthetic, not IBKR data)."""
    def f(sym: str) -> FileRow:
        m = engine._m(sym)
        up = float(m.pct_up_on_day or 0)
        et = engine.clock.to_et(engine.now())
        tod = 1.0 + 0.3 * (et.hour >= 9 and et.hour < 11)
        return FileRow(round(max(0.25, 8 + 90 * up) * tod, 2), round(-max(0.25, 8 + 90 * up) * tod + 4.8, 2),
                       int(max(0, 600_000 * (1 - min(up, 0.95)))))
    return f


def sample_symbols(engine, tracker, focus: list[str], min_pct: float) -> list[str]:
    """Once a move has begun: watched tickers up at least min_pct, the focused ticker and open shorts."""
    out = list(focus[:1])
    for s, tr in engine.trades.items():
        if tr.side.value == "short" and s not in out:
            out.append(s)
    if tracker is not None:
        for w in sorted(tracker.watched.values(), key=lambda w: -w.max_pct):
            if float(w.max_pct) >= min_pct and w.symbol not in out:
                out.append(w.symbol)
    return out

