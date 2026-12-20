"""Data collection and storage policy (SPEC §12).

What is written, by whom:
- Order-flow bars (1 s, 5 s, 1 min: OHLCV + buy/sell volume, delta, per-second quote imbalance) for every
  recorded ticker: kept permanently (`flow_bars`).
- Raw trades for tickers traded or flagged (movers): gzip CSV per day per ticker under data/raw/, kept
  `raw_trades_days` (90) days, then deleted. Raw bid/ask quotes are never stored.
- Shortable shares (and borrow fee when the broker gives one) each time they change (`borrow`).
- Daily snapshots of shares outstanding / float proxy come from the SEC module (`shares`).
- Actual daily disk use of the data folder (`storage_log`), so limits can be set from real numbers.

All writing runs on a background thread in batches, so the trading loop never waits for the disk.
The app warns when the drive holding the data folder falls below `min_free_pct` free.
"""
from __future__ import annotations

import datetime as dt
import gzip
import logging
import os
import queue
import shutil
import sqlite3
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS flow_bars (symbol TEXT, tf TEXT, t INTEGER, o TEXT, h TEXT, l TEXT, c TEXT, v INTEGER,
                                      buy INTEGER, sell INTEGER, delta INTEGER, qimb REAL,
                                      PRIMARY KEY (symbol, tf, t));
CREATE TABLE IF NOT EXISTS borrow (ts REAL, symbol TEXT, shortable INTEGER, fee_pct REAL);
CREATE TABLE IF NOT EXISTS shares (day TEXT, symbol TEXT, shares_out INTEGER, float_proxy INTEGER, source TEXT,
                                   PRIMARY KEY (day, symbol));
CREATE TABLE IF NOT EXISTS hist_bars (symbol TEXT, tf TEXT, t INTEGER, o REAL, h REAL, l REAL, c REAL, v INTEGER,
                                      source TEXT, PRIMARY KEY (symbol, tf, t));
CREATE TABLE IF NOT EXISTS storage_log (day TEXT PRIMARY KEY, data_bytes INTEGER, free_pct REAL);
"""


class Writer:
    """Background batch writer. `put(sql, params)`; flushed every `interval` seconds or `batch` rows."""

    def __init__(self, path: str, interval: float = 1.0, batch: int = 500, threaded: bool = True):
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.q: queue.Queue = queue.Queue()
        self.interval, self.batch = interval, batch
        self.lock = threading.Lock()
        self.threaded = threaded
        self._stop = threading.Event()
        if threaded:
            self.t = threading.Thread(target=self._run, name="recorder", daemon=True)
            try:                                     # low priority where the OS allows it (SPEC §12.5)
                os.nice(5)  # type: ignore[attr-defined]
            except (AttributeError, OSError):
                pass
            self.t.start()

    def put(self, sql: str, params: tuple) -> None:
        self.q.put((sql, params))
        if not self.threaded:
            self.flush()

    def flush(self) -> int:
        items = []
        while True:
            try:
                items.append(self.q.get_nowait())
            except queue.Empty:
                break
        if not items:
            return 0
        with self.lock:
            self.db.execute("BEGIN")
            for sql, params in items:
                self.db.execute(sql, params)
            self.db.execute("COMMIT")
        return len(items)

    def query(self, sql: str, params: tuple = ()) -> list:
        self.flush()
        with self.lock:
            return self.db.execute(sql, params).fetchall()

    def _run(self) -> None:
        while not self._stop.is_set():
            time.sleep(self.interval)
            try:
                self.flush()
            except Exception:  # noqa: BLE001 - recording must never take trading down
                log.exception("recorder flush failed")

    def close(self) -> None:
        self._stop.set()
        self.flush()


class RawTrades:
    """Raw trades for traded/flagged tickers: data/raw/<day>/<SYMBOL>.csv.gz (ts,price,size,side)."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.buf: dict[tuple[str, str], list[str]] = {}

    def add(self, day: str, symbol: str, ts: float, price, size: int, side: str) -> None:
        self.buf.setdefault((day, symbol), []).append(f"{ts:.3f},{price},{size},{side}\n")

    def flush(self) -> None:
        buf, self.buf = self.buf, {}
        for (day, sym), lines in buf.items():
            d = self.root / day
            d.mkdir(parents=True, exist_ok=True)
            with gzip.open(d / f"{sym}.csv.gz", "at") as f:      # appending adds a gzip member: still one valid file
                f.writelines(lines)

    def purge(self, today: dt.date, keep_days: int) -> list[str]:
        """Delete day folders older than keep_days. Returns the folders removed."""
        gone = []
        if not self.root.exists():
            return gone
        for d in self.root.iterdir():
            try:
                day = dt.date.fromisoformat(d.name)
            except ValueError:
                continue
            if (today - day).days > keep_days:
                shutil.rmtree(d, ignore_errors=True)
                gone.append(d.name)
        return gone


def folder_bytes(path: str | Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def free_pct(path: str | Path) -> float:
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    u = shutil.disk_usage(p)
    return u.free / u.total if u.total else 1.0


class Recorder:
    """Hooks into the engine: records tracked tickers' order-flow bars, raw trades and borrow changes."""

    def __init__(self, cfg, engine, writer: Writer, raw: RawTrades | None = None,
                 tracked=None, data_dir: str | Path = "data"):
        self.cfg = cfg
        self.st = cfg.get("storage", {})
        self.engine = engine
        self.w = writer
        self.raw = raw
        self.tracked = tracked or (lambda: set())       # callable -> set of symbols to record (movers, watchlist)
        self.data_dir = Path(data_dir)
        self._borrow: dict[str, int | None] = {}
        self._last_maint = 0.0
        self._space_warned_day = None
        engine.trade_hooks.append(self.on_trade)

    def recording(self, sym: str) -> bool:
        return sym in self.tracked() or sym in self.engine.trades

    def on_trade(self, sym: str, ts: float, price) -> None:
        if not self.recording(sym):
            return
        m = self.engine._m(sym)
        for tf, b in m.flow.completed:
            if tf == "1s" and not self.st.get("record_1s", True):
                continue
            self.w.put("INSERT OR REPLACE INTO flow_bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (sym, tf, *b.to_row()))
        if self.raw is not None and m.flow.trades:
            t = m.flow.trades[-1]
            day = self.engine.clock.to_et(ts).date().isoformat()
            self.raw.add(day, sym, t[0], t[1], t[2], t[3])

    def borrow(self, sym: str, shortable: int | None, fee_pct: float | None = None) -> None:
        if self._borrow.get(sym, -1) != shortable:
            self._borrow[sym] = shortable
            self.w.put("INSERT INTO borrow VALUES (?,?,?,?)", (self.engine.now(), sym, shortable, fee_pct))

    def maintenance(self) -> None:
        """Every minute: flush raw trades, log borrow for recorded tickers, once a day log disk use, purge old raw
        trades and warn on low disk space."""
        now = self.engine.now()
        if self.raw is not None:
            self.raw.flush()
        for sym in set(self.tracked()) | set(self.engine.trades):
            try:
                self.borrow(sym, self.engine.broker.shortable_shares(sym))
            except Exception:  # noqa: BLE001
                pass
        if now - self._last_maint < 3600:
            return
        self._last_maint = now
        today = self.engine.clock.to_et(now).date()
        fp = free_pct(self.data_dir)
        self.w.put("INSERT OR REPLACE INTO storage_log VALUES (?,?,?)",
                   (today.isoformat(), folder_bytes(self.data_dir), round(fp, 4)))
        if self.raw is not None:
            gone = self.raw.purge(today, int(self.st.get("raw_trades_days", 90)))
            if gone:
                log.info("deleted raw trades for %s", gone)
        if fp < float(self.st.get("min_free_pct", 0.20)) and self._space_warned_day != today:
            self._space_warned_day = today
            self.engine.alert("warn", None, f"disk space low: {fp * 100:.0f}% free on the data drive")
