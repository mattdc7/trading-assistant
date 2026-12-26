"""Engine process: broker connection, engine, 1-second guard tick and the local WebSocket for the UI.

    python -m engine.main --demo              # simulated broker + synthetic prices (no IBKR needed)
    python -m engine.main                     # IBKR paper (needs IB Gateway paper + `python -m engine.risk.service`)

The UI (ui/) connects to ws://127.0.0.1:8766.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import time
from decimal import Decimal

import websockets

from .app import Engine, EngineStore
from .config import load_config
from .models import Action, D, EntryPreview, Rejection, Side
from .sizing import cushion, cushioned

log = logging.getLogger("engine")
WS_PORT = 8766


# ------------------------------------------------------------------ demo price feed
async def demo_feed(broker, symbol: str, start: Decimal, seed: int, quotes: bool = True, engine=None,
                    pause_s: float = 300.0) -> None:
    """Random walk with bursts, printed as trades with a 1-3 cent spread.

    Follows the LULD rules like a real ticker: no trade prints outside the halt bands; if the bid sits at
    the upper band (or the offer at the lower band) for 15 s, trading pauses for 5 minutes and reopens
    with a new reference price. (Overnight bands only stop prints; there is no automatic pause.)"""
    rnd = random.Random(seed)
    px = float(start)
    drift = 0.0
    pinned_since = None
    halt_until = 0.0
    spread = Decimal("0.01")
    luld = engine._m(symbol).luld if engine is not None else None
    while True:
        now = time.time()
        if symbol in broker.halted:
            if now >= halt_until:
                px = max(0.5, px * (1 + rnd.uniform(-0.05, 0.05)))      # reopening auction price
                p = Decimal(f"{px:.2f}")
                if luld is not None:
                    luld.reopen(now, p)
                broker.set_halted(symbol, False)
                broker.print_trade(symbol, p, rnd.randint(50, 200) * 100, ts=now)
                if quotes:
                    broker.set_quote(symbol, p, p + Decimal("0.01"), ts=now)
            await asyncio.sleep(0.25)
            continue
        if rnd.random() < 0.01:
            drift = rnd.choice([-1, 1]) * rnd.uniform(0.0002, 0.0008)
        drift *= 0.995
        px = max(0.5, px * (1 + drift + rnd.gauss(0, 0.0012)))
        p = Decimal(f"{px:.2f}")
        if rnd.random() < 0.03:                              # the spread changes now and then, not every print
            spread = Decimal(rnd.choice(["0.01", "0.01", "0.01", "0.02", "0.03"]))
        hb = engine._m(symbol).halt_bands(now) if engine is not None else None
        if hb is not None:
            p = min(max(p, hb.lower), hb.upper)                   # nothing prints outside the bands
            px = float(p)
        bid, ask = (p - spread, p) if rnd.random() < 0.5 else (p, p + spread)   # the print hit the ask or the bid
        if hb is not None:
            if p >= hb.upper:
                bid, ask = hb.upper, hb.upper + spread           # limit up: best bid at the band
            elif p <= hb.lower:
                bid, ask = max(Decimal("0.01"), hb.lower - spread), hb.lower
        broker.print_trade(symbol, p, rnd.randint(1, 30) * 100, ts=now)
        if quotes:
            broker.set_quote(symbol, bid, ask, ts=now)
        pinned = hb is not None and hb.kind == "regular" and (bid >= hb.upper or ask <= hb.lower)
        if pinned:
            pinned_since = pinned_since or now
            if now - pinned_since >= 15:
                halt_until = now + pause_s
                pinned_since = None
                broker.set_halted(symbol, True, "LULD volatility pause (5 min)")
        else:
            pinned_since = None
        await asyncio.sleep(0.25)


def demo_daily(start: Decimal, seed: int, days: int = 120) -> list[dict]:
    """Made-up daily history for the demo chart: a quiet small cap that closed at 70% of the start price."""
    import datetime as _dt
    from .sessions import ET
    rnd = random.Random(seed + 2)
    today = _dt.datetime.now(ET).date()
    px = float(start) * 0.7 * 1.6
    out = []
    d = today - _dt.timedelta(days=days * 7 // 5 + 3)
    while d < today:
        if d.weekday() < 5:
            o = px
            px = max(0.3, px * (1 + rnd.gauss(-0.004, 0.035)))
            hi, lo = max(o, px) * (1 + abs(rnd.gauss(0, 0.02))), min(o, px) * (1 - abs(rnd.gauss(0, 0.02)))
            out.append({"time": int(_dt.datetime(d.year, d.month, d.day, tzinfo=ET).timestamp()),
                        "open": round(o, 2), "high": round(hi, 2), "low": round(lo, 2), "close": round(px, 2),
                        "volume": rnd.randint(2, 40) * 10000})
        d += _dt.timedelta(days=1)
    if out:
        out[-1]["close"] = round(float(start) * 0.7, 2)          # yesterday's close = the demo's prior close
        out[-1]["low"] = min(out[-1]["low"], out[-1]["close"]); out[-1]["high"] = max(out[-1]["high"], out[-1]["close"])
    return out


def demo_multiday(daily: list[dict], seed: int, days: int = 4) -> list[dict]:
    """Made-up 5-min bars (4:00-20:00 ET) for the demo's last few days, following the demo daily bars."""
    import datetime as _dt
    from .sessions import ET
    rnd = random.Random(seed + 3)
    out = []
    for d in daily[-days:]:
        day = _dt.datetime.fromtimestamp(d["time"], ET).date()
        t0 = _dt.datetime(day.year, day.month, day.day, 4, 0, tzinfo=ET).timestamp()
        n = 16 * 12
        px = float(d["open"])
        target = float(d["close"])
        for i in range(n):
            o = px
            px = max(0.3, px + (target - px) / max(1, n - i) + rnd.gauss(0, 0.006) * px)
            hi, lo = max(o, px) * (1 + abs(rnd.gauss(0, 0.004))), min(o, px) * (1 - abs(rnd.gauss(0, 0.004)))
            in_reg = 66 <= i < 144
            out.append({"time": int(t0 + i * 300), "open": round(o, 2), "high": round(hi, 2), "low": round(lo, 2),
                        "close": round(px, 2), "volume": rnd.randint(1, 30 if in_reg else 6) * 1000})
    return out


def demo_prev1m(multiday: list[dict], seed: int) -> list[dict]:
    """The demo's previous day in 1-min bars, made from its 5-min bars."""
    if not multiday:
        return []
    rnd = random.Random(seed + 4)
    day_start = multiday[-1]["time"] - 191 * 300
    out = []
    for b in [x for x in multiday if x["time"] >= day_start]:
        px = b["open"]
        for k in range(5):
            c = b["close"] if k == 4 else round(px + (b["close"] - b["open"]) / 5 + rnd.gauss(0, 0.003) * px, 2)
            hi = round(min(b["high"], max(px, c) * (1 + abs(rnd.gauss(0, 0.002)))), 2)
            lo = round(max(b["low"], min(px, c) * (1 - abs(rnd.gauss(0, 0.002)))), 2)
            out.append({"time": b["time"] + 60 * k, "open": round(px, 2), "high": max(hi, px, c), "low": min(lo, px, c),
                        "close": c, "volume": max(100, b["volume"] // 5)})
            px = c
    return out


def seed_history(broker, symbol: str, start: Decimal, seed: int, minutes: int = 90) -> Decimal:
    """Demo history from 4:00 ET today (yesterday before 4:00) up to now, so pre-market, regular and
    after-hours highs/lows all exist like on a real trading day. Every 10 s, then every 5 s for the last
    `minutes` minutes."""
    import datetime as _dt
    import math
    from .sessions import ET
    rnd = random.Random(seed + 1)
    now = time.time()
    et_now = _dt.datetime.fromtimestamp(now, ET)
    day = et_now.date() if et_now.hour >= 4 else et_now.date() - _dt.timedelta(days=1)
    t = _dt.datetime(day.year, day.month, day.day, 4, 0, tzinfo=ET).timestamp()
    times = []
    while t < now - 5:
        times.append(t)
        t += 5 if t > now - minutes * 60 else 10
    px = float(start) * 0.78
    step = math.log(float(start) / px) / max(1, len(times))
    for t in times:
        px = max(0.5, px * math.exp(step + rnd.gauss(0, 0.0018)))
        broker.print_trade(symbol, Decimal(f"{px:.2f}"), rnd.randint(1, 30) * 100, ts=t)
    return Decimal(f"{px:.2f}")


# ------------------------------------------------------------------ UI protocol
def bars_payload(engine: Engine, sym: str) -> dict:
    m = engine._m(sym)
    out = {}
    for name, bb in (("5s", m.bars_5s), ("1m", m.bars_1m)):
        bars = [b.to_json() for b in bb.bars[-2000:]]
        if bb.current:
            bars.append(bb.current.to_json())
        out[name] = bars
    vw = []
    for seg in m.vwap_segments:
        pts = {}
        for t, v in seg.points:
            pts[t - t % 5] = v
        vw.append([{"time": t, "value": float(v)} for t, v in sorted(pts.items()) if v is not None])
    out["vwap"] = vw
    out["5m_hist"] = list(m.multiday)
    out["1m_prev"] = list(m.prev1m)
    out["15m"] = aggregate(out["1m"], 900)
    from .orderflow import footprint_rows
    day0 = min((b["time"] for b in out["1m"]), default=0)
    out["fp"] = {str(t): footprint_rows(c) for t, c in m.flow.fp.items() if t >= day0}
    out["flow5"] = flow5_rows(m)
    out["1d"] = list(m.daily) + aggregate_days(out["1m"], engine)
    return out


def aggregate(bars: list[dict], seconds: int) -> list[dict]:
    out: list[dict] = []
    for b in bars:
        t = b["time"] - b["time"] % seconds
        if out and out[-1]["time"] == t:
            o = out[-1]
            o["high"] = max(o["high"], b["high"]); o["low"] = min(o["low"], b["low"])
            o["close"] = b["close"]; o["volume"] = o.get("volume", 0) + b.get("volume", 0)
        else:
            out.append({**b, "time": t})
    return out


def aggregate_days(bars: list[dict], engine) -> list[dict]:
    """Today's daily bar(s) from the intraday 1-min bars (time = ET midnight)."""
    out: list[dict] = []
    for b in bars:
        d = engine.clock.to_et(b["time"]).date()
        from .sessions import ET
        import datetime as _dt
        t = int(_dt.datetime(d.year, d.month, d.day, tzinfo=ET).timestamp())
        if out and out[-1]["time"] == t:
            o = out[-1]
            o["high"] = max(o["high"], b["high"]); o["low"] = min(o["low"], b["low"]); o["close"] = b["close"]
        elif not out or t > out[-1]["time"]:
            out.append({**b, "time": t})
    return out


def book_payload(engine, s: str) -> dict:
    m = engine._m(s)
    dp = engine.broker.depth(s)
    book = None
    if dp is not None:
        bids, asks = dp
        book = {"bids": [[float(p), z, v] for p, z, v in bids[:60]], "asks": [[float(p), z, v] for p, z, v in asks[:60]]}
    # today's volume traded at each price near the last price, for the ladder's volume column
    vap = []
    if m.last is not None:
        lo, hi = m.last * D("0.85"), m.last * D("1.15")
        vap = [[float(p), v[0], v[1]] for p, v in m.flow.vap.items() if lo <= p <= hi]
    return {"book": book, "tape": list(m.tape)[-40:], "vap": vap}


def scan_command(c: str, msg: dict) -> dict:
    """Saved scans: list, read results (any day), save, delete, run now."""
    from .scans import FIELDS, KINDS
    r = SCANS["runner"]
    if r is None:
        return {"ok": False, "error": "scanner is starting"}
    book = r.book
    if c == "scans":
        return {"ok": True, "scans": book.defs, "kinds": KINDS, "fields": {k: list(v) for k, v in FIELDS.items()}}
    sid = str(msg.get("scan_id") or "")           # "id" is the message's own id
    if c == "scan_state":
        day = msg.get("day")
        if day is not None and not (isinstance(day, str) and len(day) == 10 and day[4] == "-"):
            return {"ok": False, "error": "bad day"}
        if book.get(sid) is None:
            return {"ok": False, "error": "no such scan"}
        return {"ok": True, **r.state(sid, day)}
    if c == "scan_save":
        s = book.save(dict(msg.get("scan") or {}))
        r.apply_live()
        r.start(s["id"])
        return {"ok": True, "scan": s, "info": f"saved \"{s['name']}\"; scanning now"}
    if c == "scan_delete":
        book.delete(sid)
        return {"ok": True, "info": "scan deleted"}
    if c == "scan_run":
        if book.get(sid) is None:
            return {"ok": False, "error": "no such scan"}
        r.start(sid)
        return {"ok": True, "info": "scanning now"}
    return {"ok": False, "error": f"unknown command {c}"}


SCAN_CMDS = {"scans", "scan_state", "scan_save", "scan_delete", "scan_run"}
SCANS: dict = {"runner": None}


TIMING: dict = {"dt": None}


def timing_loop(cfg, engine, broker, tracker):
    """Low/high-of-day timing of each mover day (engine/daytiming.py), from IBKR 1-minute history."""
    from .daytiming import DayTiming, collect_loop
    dtm = DayTiming(cfg.get("daytiming", {}).get("db", "data/daytiming.sqlite"),
                    int(cfg.get("daytiming", {}).get("min_days", 20)))
    TIMING["dt"] = dtm

    def symbols_for_day() -> dict:
        out: dict = {}
        try:
            for day, sym in tracker.store.db.execute("SELECT day, symbol FROM movers WHERE mover_since IS NOT NULL"):
                out.setdefault(day, set()).add(sym)
        except Exception:  # noqa: BLE001
            pass
        r = SCANS.get("runner")
        if r is not None:
            for day, sym in r.book.db.execute("SELECT day, symbol FROM results WHERE scan_id='intraday'"):
                out.setdefault(day, set()).add(sym)
        return {d: sorted(v) for d, v in out.items()}
    return collect_loop(dtm, broker, engine.clock, engine.now, symbols_for_day)


def start_scans(cfg, engine, source, tracker, demo: bool):
    from .scans import ScanBook, ScanRunner
    sc = cfg.get("scans", {})
    book = ScanBook(sc.get("defs", "data/scans.json"), ":memory:" if demo else sc.get("db", "data/scans.sqlite"))

    def recorded(day: str) -> list[str]:
        try:
            return [r[0] for r in tracker.store.db.execute("SELECT symbol FROM movers WHERE day=?", (day,))]
        except Exception:  # noqa: BLE001
            return []
    runner = ScanRunner(book, source, engine.clock, engine.now, recorded, cfg.movers)
    SCANS["runner"] = runner
    return runner.loop(float(sc.get("interval_s", 300)))


def handle_command(engine: Engine, msg: dict) -> dict:
    sym = msg.get("symbol")
    c = msg.get("cmd")
    if c in SCAN_CMDS:
        return scan_command(c, msg)
    if c == "level":
        price = msg.get("price")
        if price is not None and msg.get("cushion"):
            q = engine.quote(sym)
            if q is not None:
                price = cushioned(D(price), (q.bid + q.ask) / 2, q, engine.cfg)
        engine.set_level(sym, price)
        return {"ok": True, "info": "risk level cleared" if msg.get("price") is None else f"risk level {msg.get('price')}"}
    if c == "level_key":
        m = engine._m(sym)
        k = msg["key"]
        lc, cur = m.bars_1m.last_completed, m.bars_1m.current
        val = {"Q": m.hod or m.pm_high or m.ah_high, "W": m.pm_high, "E": lc and lc.h, "EN": cur and cur.h,
               "Z": m.lod or m.pm_low or m.ah_low, "X": m.pm_low, "C": lc and lc.l, "CN": cur and cur.l}[k]
        names = dict(Q="HOD", W="PM high", E="1-min high", EN="current 1-min high", Z="LOD", X="PM low",
                     C="1-min low", CN="current 1-min low")
        if val is None:
            return {"ok": False, "error": f"no {names[k]} yet this session"}
        q = engine.quote(sym)
        if q is None:
            return {"ok": False, "error": "no quote"}
        top = k in ("Q", "W", "E", "EN")
        # Trader 2026-12-18: the stop sits beyond the level by the spread (min 2 cents), not on it.
        val = D(val) + cushion(q, engine.cfg) if top else D(val) - cushion(q, engine.cfg)
        if sym in engine.trades:
            tr = engine.trades[sym]
            if top != (tr.side is Side.SHORT):
                return {"ok": False, "error": "that level key is for the other side"}
            err = engine.move_stop(sym, val)
            return {"ok": err is None, "error": err, "info": None if err else f"stop {val} ({names[k]} + cushion)"}
        engine.set_level(sym, val)
        return {"ok": True, "info": f"risk level {val} ({names[k]} {'+' if top else '−'} cushion)"}
    if c == "auto_exit":
        msg_ = engine.toggle_auto_exit(sym)
        return {"ok": msg_ != "no position", "error": msg_, "info": msg_}
    if c == "enter":
        r = engine.enter(sym, Side(msg["side"]), bool(msg.get("big")))
        if isinstance(r, Rejection):
            return {"ok": False, "error": r.reason}
        return {"ok": True, "shares": r.shares, "warnings": r.warnings}
    if c == "exit_full":
        engine.full_exit(sym)
        return {"ok": True}
    if c == "exit_partial":
        return {"ok": True, "info": engine.partial_exit(sym, Decimal(str(msg["fraction"])))}
    if c == "stop":
        price = msg.get("price")
        if price is not None and msg.get("cushion") and engine.quote(sym) is not None:
            q = engine.quote(sym)
            price = cushioned(D(price), (q.bid + q.ask) / 2, q, engine.cfg)
        err = engine.move_stop(sym, price) if price is not None else engine.stop_to(sym, msg["which"])
        return {"ok": err is None, "error": err}
    if c == "target":
        engine.set_target(sym, r_mult=msg.get("r"), price=msg.get("price"))
        return {"ok": True}
    if c == "target_size":
        return {"ok": True, "size": float(engine.cycle_target_size(sym))}
    if c == "escape":
        engine.escape(sym)
        return {"ok": True}
    if c == "flip":
        if msg.get("price") is None:
            return {"ok": False, "error": "set the new risk level first"}
        err = engine.flip(sym, msg["price"])
        return {"ok": False, "error": err} if err else {"ok": True, "info": "flip: closing, then entering the other side"}
    if c == "arm":
        r = engine.arm(sym, Side(msg["side"]), Decimal(str(msg["trigger"])), bool(msg.get("big")))
        if isinstance(r, Rejection):
            return {"ok": False, "error": r.reason}
        return {"ok": True, "info": f"armed {r.side.value} {'above' if r.direction > 0 else 'below'} {r.trigger}"}
    if c == "disarm":
        n = engine.disarm(sym, "trader")
        return {"ok": True, "info": f"{n} disarmed"}
    if c in ("session_trades", "journal_month", "journal_day", "ticker_log", "journal_note", "thumb",
             "journal_growth", "chart_data", "day_shot", "traded_today", "pattern_stats", "journal_whatif", "journal_timing", "journal_timing_set", "pc_info"):
        return journal_command(engine, c, msg)
    if c == "exec_stats":
        return {"ok": True, "stats": engine.execution_stats()}
    if c == "panic":
        engine.panic(None if msg.get("all") else sym)
        return {"ok": True}
    if c == "guard_ack":
        engine.guard_ack(sym)
        return {"ok": True}
    return {"ok": False, "error": f"unknown command {c}"}


async def ui_server(engine: Engine, symbols: list[str], movers=None, on_focus=None) -> None:
    """Each window shows one focused ticker; it can switch with {"cmd": "focus", "symbol": ...}."""
    clients: dict = {}                                   # websocket -> focused symbol

    async def send_init(ws, s):
        await ws.send(json.dumps({"type": "init", "symbol": s, "bars": bars_payload(engine, s),
                                  "snapshot": engine.snapshot(s)}, default=str))

    async def handler(ws):
        path = getattr(getattr(ws, "request", None), "path", "") or ""
        if path.rstrip("/").endswith("/journal"):
            # the journal window: commands only, no charts, no depth subscription, no pushed updates
            async for raw in ws:
                msg = json.loads(raw)
                try:
                    res = handle_command(engine, msg) if str(msg.get("cmd", "")) in JOURNAL_CMDS else \
                        {"ok": False, "error": "the journal window can only read the journal"}
                except Exception as e:  # noqa: BLE001
                    log.exception("journal command failed")
                    res = {"ok": False, "error": str(e)}
                await ws.send(json.dumps({"type": "result", "cmd": msg.get("cmd"), "id": msg.get("id"), **res}, default=str))
            return
        clients[ws] = symbols[0]
        engine.broker.subscribe_depth(symbols[0])
        try:
            await send_init(ws, symbols[0])
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("cmd") == "focus":
                    s = str(msg.get("symbol", "")).strip().upper()
                    if not s.isalnum() or len(s) > 6:
                        res = {"ok": False, "error": f"not a ticker: {s!r}"}
                    else:
                        if on_focus is not None:
                            on_focus(s)
                        engine.broker.subscribe_depth(s)
                        clients[ws] = s
                        await send_init(ws, s)
                        res = {"ok": True, "info": f"showing {s}"}
                else:
                    try:
                        res = handle_command(engine, msg)
                    except Exception as e:  # noqa: BLE001 - report to the UI, keep serving
                        log.exception("command failed")
                        res = {"ok": False, "error": str(e)}
                await ws.send(json.dumps({"type": "result", "cmd": msg.get("cmd"), "id": msg.get("id"), **res},
                                         default=str))
        finally:
            clients.pop(ws, None)

    async def pusher():
        while True:
            await asyncio.sleep(0.2)
            if not clients:
                continue
            mv = movers.snapshot() if movers is not None else []
            alerts = [{"level": a.level, "symbol": a.symbol, "text": a.text, "ts": a.ts} for a in engine.alerts[-12:]]
            cache: dict = {}
            for ws, s in list(clients.items()):
                if s not in cache:
                    m = engine._m(s)
                    cache[s] = json.dumps({"type": "update", "symbol": s, "snapshot": engine.snapshot(s),
                                           "bar5s": m.bars_5s.current.to_json() if m.bars_5s.current else None,
                                           "bar1m": m.bars_1m.current.to_json() if m.bars_1m.current else None,
                                           "vwap": float(m.vwap) if m.vwap is not None else None,
                                           "fp_recent": fp_recent(m), "flow5_recent": flow5_rows(m, 2),
                                           "scanner": SCANNER,
                                           "movers": mv, "update_available": UPDATE["available"],
                                           **book_payload(engine, s),
                                           "alerts": alerts}, default=str)
                try:
                    await ws.send(cache[s])
                except Exception:  # noqa: BLE001
                    clients.pop(ws, None)

    async with websockets.serve(handler, "127.0.0.1", WS_PORT):
        await pusher()


from .scans import DemoScanSource, IBKRScanSource  # noqa: E402

UPDATE = {"available": False}
# what the scanner is doing, shown above the movers table: source, last good scan, rows, last error
SCANNER: dict = {"source": "", "last_ok": None, "candidates": 0, "error": None}


def flow5_rows(m, last: int = 0) -> list:
    """5-second bars' buy and sell volume [[t, bought, sold], ...] for the volume bars under the candles."""
    bars = list(m.flow.b5.bars) + ([m.flow.b5.current] if m.flow.b5.current is not None else [])
    return [[b.t, b.buy, b.sell] for b in (bars[-last:] if last else bars)]


def fp_recent(m) -> dict:
    """Footprint of the forming 1-min bar and the one before (its last trades may have come after the last push)."""
    from .orderflow import footprint_rows
    keys = list(m.flow.fp)[-2:]
    return {str(t): footprint_rows(m.flow.fp[t]) for t in keys}


async def update_watch(interval: float = 300.0) -> None:
    """Checks GitHub for a newer version. The app never updates itself mid-session (an engine restart
    with a position open is a risk); the launchers install updates on the next start."""
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent

    def check() -> bool:
        subprocess.run(["git", "fetch", "-q", "origin"], cwd=root, timeout=60, check=True)
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
        remote = subprocess.run(["git", "rev-parse", "@{u}"], cwd=root, capture_output=True, text=True).stdout.strip()
        return bool(remote) and head != remote

    while True:
        try:
            UPDATE["available"] = await asyncio.to_thread(check)
        except Exception:  # noqa: BLE001 - no git / no network: just don't show the banner
            pass
        await asyncio.sleep(interval)


async def guard_loop(engine: Engine, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        engine.tick()


# ------------------------------------------------------------------ journal (trader request 2026-12-20)
JOURNAL_CMDS = {"session_trades", "journal_month", "journal_day", "ticker_log", "journal_note", "exec_stats",
                "journal_growth", "pattern_stats", "journal_whatif", "journal_timing", "journal_timing_set", "pc_info"}

def journal_command(engine: Engine, c: str, msg: dict) -> dict:
    import base64
    import datetime as _dt
    from pathlib import Path

    from . import journal as J
    clock = engine.clock
    today = clock.to_et(engine.now()).date()
    day = str(msg.get("day") or today.isoformat())
    if c == "session_trades":
        return {"ok": True, "symbol": msg["symbol"], "day": day,
                "trades": J.session_trades(engine.store, clock, msg["symbol"], day)}
    if c == "journal_day":
        def live(s):
            if day != today.isoformat():
                return {}
            m = engine._m(s)
            tr = engine.trades.get(s)
            return {"price": None if m.last is None else float(m.last),
                    "prev_close": None if m.prev_close is None else float(m.prev_close),
                    "open_trade": None if not tr or not tr.held else {"held": tr.held, "avg": float(tr.avg), "side": tr.side.value}}
        acct = (engine.broker.account().accounts or [""])[0]
        return {"ok": True, "day": day, "rows": J.day_rows(engine.store, clock, day, acct, live, engine.cfg)}
    if c == "journal_month":
        y, mo = int(msg.get("year") or today.year), int(msg.get("month") or today.month)
        return {"ok": True, "month": J.month(engine.store, clock, y, mo)}
    if c == "ticker_log":
        return {"ok": True, "day": day, "rows": J.ticker_log(engine.store, clock, day)}
    if c == "journal_note":
        scope, key, field = str(msg["scope"]), str(msg["key"]), str(msg["field"])
        if scope not in ("month", "ticker") or field not in ("setup", "strategy", "data_software", "paid_interest", "borrows", "notes",
                                                         "locate", "borrow_actual"):
            return {"ok": False, "error": "unknown journal field"}
        J.set_note(engine.store, scope, key, field, str(msg.get("value", ""))[:500])
        return {"ok": True}
    if c == "pattern_stats":
        pb = engine.patterns
        if pb is None:
            return {"ok": True, "stats": None}
        from .patterns import PATTERNS
        return {"ok": True, "stats": pb.stats(force=True), "labels": {k: [v[0], v[1]] for k, v in PATTERNS.items()},
                "demo": pb.demo, "min_n": pb.min_n, "min_days": pb.min_days}
    if c == "journal_timing":
        dtm = TIMING.get("dt")
        if dtm is None:
            return {"ok": True, "timing": None, "info": "collected in Paper only (the demo has no real movers)"}
        return {"ok": True, "timing": dtm.stats()}
    if c == "pc_info":
        from . import pcinfo
        return {"ok": True, "pc": pcinfo.last("data")}
    if c == "journal_timing_set":
        dtm = TIMING.get("dt")
        if dtm is None:
            return {"ok": False, "error": "collected in Paper only"}
        pct = float(msg.get("swing_pct"))
        n = dtm.set_swing_pct(pct)
        return {"ok": True, "info": f"minimum swing {pct * 100:g}%: {n} recorded days recalculated", "timing": dtm.stats()}
    if c == "journal_whatif":
        from . import whatif as W
        rows = J.with_short_costs(engine.store, clock, [j for j in engine.store.journal_rows() if j.get("trade_id")])
        return {"ok": True, "whatif": W.summary(rows, engine.store.db, int(engine.cfg.get("journal", {}).get("whatif_min_trades", 20)))}
    if c == "journal_growth":
        start = float(engine.cfg.get("account", {}).get("virtual_start", 2000))
        return {"ok": True, "growth": J.growth(engine.store, clock, start)}
    if c == "chart_data":
        # 1-min bars and the session's trades for one ticker: the UI draws them off screen for the day's pictures
        s_ = str(msg["symbol"]).upper()
        m = engine._m(s_)
        bars = [b.to_json() for b in m.bars_1m.bars if m.day is None or clock.to_et(b.t).date() == m.day]
        if m.bars_1m.current is not None:
            bars.append(m.bars_1m.current.to_json())
        return {"ok": True, "symbol": s_, "day": day, "bars": bars,
                "trades": J.session_trades(engine.store, clock, s_, day)}
    if c == "day_shot":
        # the day's chart with every trade marked (0 = whole day, n = zoomed on trade n)
        data = str(msg.get("png", ""))
        if not data.startswith("data:image/png;base64,") or len(data) > 4_000_000:
            return {"ok": False, "error": "bad image"}
        s_ = "".join(ch for ch in str(msg.get("symbol", "")).upper() if ch.isalnum())[:8]
        n = int(msg.get("n", 0))
        try:
            _dt.date.fromisoformat(day)
        except ValueError:
            return {"ok": False, "error": "bad day"}
        folder = Path("data") / "shots" / day
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{s_}_{n}.png").write_bytes(base64.b64decode(data.split(",", 1)[1]))
        return {"ok": True}
    if c == "traded_today":
        return {"ok": True, "day": day, "symbols": sorted({r["symbol"] for r in engine.store.executions()
                                                          if J._day(clock, r["ts"]) == day})}
    if c == "thumb":
        # small chart picture per trade (SPEC §12: optional thumbnail), saved next to the database
        data = str(msg.get("png", ""))
        if not data.startswith("data:image/png;base64,") or len(data) > 2_000_000:
            return {"ok": False, "error": "bad image"}
        tid = "".join(ch for ch in str(msg.get("trade_id", "")) if ch.isalnum() or ch in "-_")
        folder = Path("data") / "thumbs"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{tid}.png"
        path.write_bytes(base64.b64decode(data.split(",", 1)[1]))
        return {"ok": engine.store.set_thumb(tid, str(path))}
    return {"ok": False, "error": c}


def log_tickers(engine: Engine, intel, tracker, symbols) -> None:
    from .journal import live_ticker_snapshot, save_ticker_log
    day = engine.clock.to_et(engine.now()).date().isoformat()
    for s_ in symbols:
        if engine._m(s_).last is not None:
            save_ticker_log(engine.store, day, s_, live_ticker_snapshot(engine, s_, intel, tracker))


# ------------------------------------------------------------------ phases 4-5 wiring
def build_intel(cfg, engine, tracker, *, demo: bool):
    """Recorder, SEC filings, Alpaca, macro alerts and scoring. Demo keeps everything in memory."""
    from .alpaca import AlpacaData
    from .intel import Intel
    from .recorder import RawTrades, Recorder, Writer
    from .scoring import MoverHistory
    from .sec import EdgarClient, FilingWatch

    st = cfg.storage
    writer = Writer(":memory:" if demo else str(st.db))
    raw = None if demo else RawTrades(st.raw_dir)
    recorder = Recorder(cfg, engine, writer, raw, tracked=lambda: set(tracker.watched), data_dir="data")
    history = MoverHistory(":memory:" if demo else str(cfg.scoring.db))
    pending: list = []
    filings = None
    ua = str(cfg.sec.get("user_agent", "") or "")
    if not demo and ua:
        filings = FilingWatch(EdgarClient(ua), alert=lambda lvl, sym, text: pending.append((lvl, sym, text)))
    alpaca = AlpacaData() if (not demo and cfg.alpaca.get("enabled", True)) else None
    intel = Intel(cfg, engine, tracker, recorder, history, filings, alpaca)
    intel.pending_alerts = pending
    from .borrow import BorrowTracker, ShortFile, demo_fee_model
    intel.borrow = BorrowTracker(cfg, engine, writer, None if demo else ShortFile())
    if demo:
        intel.borrow.fee_model = demo_fee_model(engine)
    from .patterns import PatternBook
    # demo prices are a random walk: their pattern results live in memory only and never count
    from .whatif import PathRecorder
    PathRecorder(engine, engine.store.db)                # 1-min bars around each trade, for the what-if tab
    PatternBook(cfg, engine, ":memory:" if demo else str(cfg.get("patterns", {}).get("db", "data/patterns.sqlite")), demo=demo)
    return intel


async def borrow_loop(cfg, intel, tracker) -> None:
    """Borrow samples every borrow.sample_s; IBKR's short-stock file every borrow.file_poll_s (worker thread)."""
    from .borrow import sample_symbols
    b = intel.borrow
    last_file = 0.0
    while True:
        try:
            if b.file is not None and time.time() - last_file >= float(cfg.borrow.file_poll_s):
                last_file = time.time()
                if await asyncio.to_thread(b.file.poll):
                    log.info("IBKR short-stock file updated: %s", b.file.stamp)
            b.sample(sample_symbols(intel.engine, tracker, intel.focus, float(cfg.borrow.start_pct)))
        except Exception:  # noqa: BLE001 - borrow data must never stop trading
            log.exception("borrow sampling failed")
        await asyncio.sleep(float(cfg.borrow.sample_s))


def flush_intel_alerts(intel, engine) -> None:
    while intel.pending_alerts:
        lvl, sym, text = intel.pending_alerts.pop(0)
        engine.alert(lvl, sym, text)


async def intel_loop(cfg, engine, intel, tracker, symbols_fn) -> None:
    """Every minute: storage maintenance, mover features; every sec.poll_s: SEC filings; news every news_poll_s."""
    last_sec = last_news = 0.0
    while True:
        try:
            intel.recorder.maintenance()
            intel.record_mover_features()
            log_tickers(engine, intel, tracker, list(dict.fromkeys(
                list(intel.focus[:1]) + list(engine.trades) + list(tracker.watched if tracker else []))))
            now = time.time()
            syms = symbols_fn()
            if intel.filings is not None and now - last_sec >= float(cfg.sec.poll_s):
                last_sec = now
                await asyncio.to_thread(intel.poll_filings, syms[: int(cfg.sec.max_symbols)])
                flush_intel_alerts(intel, engine)
            if intel.alpaca is not None and intel.alpaca.enabled and now - last_news >= float(cfg.alpaca.news_poll_s):
                last_news = now
                await asyncio.to_thread(intel.refresh_news, syms[:20])
        except Exception:  # noqa: BLE001 - background data work must never stop trading
            log.exception("intel loop failed")
        await asyncio.sleep(min(60.0, float(cfg.sec.poll_s)))


def seed_demo_history(intel, seed: int, n: int = 60) -> None:
    """Demo only: synthetic past movers so the score panel has something to compare with. Never written to disk."""
    from .scoring import label_day
    rnd = random.Random(seed)
    cats = ["FDA and clinical results", "contracts, partnerships and government or defense awards",
            "offerings and dilution filings", "no identifiable news", "AI, crypto and other hype themes"]
    for i in range(n):
        pc = rnd.uniform(0.8, 8)
        pct = rnd.uniform(0.3, 2.5)
        feats = {"pct_up": pct, "price": pc * (1 + pct), "shares_out": rnd.randint(2, 80) * 1_000_000,
                 "volume": rnd.randint(5, 200) * 1_000_000, "dollar_volume": None, "run_day": rnd.choice([1, 1, 1, 2, 3]),
                 "run_pct": pct, "retrace": rnd.uniform(0, 0.6), "ext_vwap": rnd.uniform(-0.1, 0.4),
                 "minutes": rnd.randint(-330, 300), "dilution": rnd.randint(0, 80), "earnings_days": rnd.randint(5, 90),
                 "catalyst": rnd.choice(cats), "session": rnd.choice(["pre", "regular"]), "sympathy": rnd.random() < 0.2,
                 "prev_close": pc, "prev_high": pc * 1.05}
        feats["turnover"] = feats["volume"] / feats["shares_out"]
        feats["mcap"] = feats["price"] * feats["shares_out"]
        day = f"2026-{(i % 11) + 1:02d}-{(i % 27) + 1:02d}"
        intel.history.save_features(day, f"PAST{i}", feats)
        pmh = pc * (1 + pct)
        fade = rnd.random() < 0.6 + feats["dilution"] / 400
        t0 = 1_700_000_000
        bars = [(t0, pc, pmh, pc, pmh * 0.98, 1000)]
        low = pmh * (rnd.uniform(0.35, 0.85) if fade else rnd.uniform(0.85, 0.98))
        high = pmh * (rnd.uniform(1.0, 1.1) if fade else rnd.uniform(1.05, 1.9))
        bars += [(t0 + 20000, pmh, high, pmh * 0.97, high * 0.98, 1000),       # regular-session high...
                 (t0 + 20060, high * 0.98, high * 0.98, low, low * 1.02 if fade else high * 0.95, 1000)]   # ...then the low
        intel.history.save_outcome(day, f"PAST{i}", label_day(bars, pc, pc * 1.05, t0 + 10000, t0 + 40000))
    intel.demo_history = True


# ------------------------------------------------------------------ entry points
async def run_demo(cfg, symbol: str) -> None:
    from .broker.sim import SimBroker
    from .movers import MoverStore, MoverTracker, SimScanner
    from .risk.core import RiskEngine, RiskStore
    from .risk.service import LocalRiskClient

    broker = SimBroker(cfg, auto=True, net_liq=str(cfg.broker.sim.net_liq_previous_close),
                       buying_power=str(cfg.broker.sim.buying_power))
    broker.shortable[symbol] = 1_000_000
    d = cfg.demo

    def ibkr_fixed(action, qty, px):
        # IBKR Pro Fixed: $0.005/share, min $1.00, max 1% of the trade value; FINRA TAF on sells
        c = min(max(D(d.commission_min), qty * D(d.commission_per_share)), qty * px * D(d.commission_max_pct))
        if action is Action.SELL:
            c += min(qty * D(d.finra_taf_per_share), Decimal("9.79")) + qty * px * D("20.60") / D(1_000_000)   # FINRA TAF + SEC fee
        return c.quantize(Decimal("0.01"))
    broker.commission_model = ibkr_fixed
    broker.overnight_ok.add(symbol)                     # demo only: lets you try entries at any hour
    risk = LocalRiskClient(RiskEngine(cfg, RiskStore(":memory:")))
    engine = Engine(cfg, broker, risk, EngineStore(":memory:"))
    start = Decimal(str(cfg.demo.start_price))
    # Other demo movers: found by the simulated scanner and recorded although never traded.
    others = {"RUNA": (Decimal("2.00"), Decimal("2.70")), "RUNB": (Decimal("3.40"), Decimal("4.60")),
              "RUNC": (Decimal("0.90"), Decimal("1.05"))}
    scanner = SimScanner()
    tracker = MoverTracker(cfg, engine, scanner, MoverStore(":memory:"))
    engine._m(symbol).set_prev_close((start * Decimal("0.7")).quantize(Decimal("0.01")))
    scanner.set(symbol, start, (start * Decimal("0.7")).quantize(Decimal("0.01")))
    for s_, (pc, px) in others.items():
        scanner.set(s_, px, pc)
        broker.shortable[s_] = 1_000_000
        broker.overnight_ok.add(s_)
    tracker.poll()
    last = seed_history(broker, symbol, start, int(cfg.demo.seed))
    engine._m(symbol).daily = demo_daily(start, int(cfg.demo.seed))
    engine._m(symbol).multiday = demo_multiday(engine._m(symbol).daily, int(cfg.demo.seed))
    engine._m(symbol).prev1m = demo_prev1m(engine._m(symbol).multiday, int(cfg.demo.seed))
    engine.start_day()
    engine.reconcile()
    engine.alert("info", None, "DEMO MODE: simulated broker and synthetic prices. No orders reach IBKR.")
    intel = build_intel(cfg, engine, tracker, demo=True)
    intel.focus = [symbol]
    seed_demo_history(intel, int(cfg.demo.seed))
    from .catalyst import classify
    demo_news = {symbol: ["DEMO Corp announces FDA fast track designation for lead program (synthetic headline)"],
                 "RUNA": ["RUNA prices $6 million registered direct offering (synthetic headline)"]}
    for s_, hl in demo_news.items():
        intel.news[s_] = [{"headline": h} for h in hl]
        intel.catalyst[s_] = classify(hl)

    async def scan_loop():
        while True:
            for s_ in others:
                m = engine._m(s_)
                if m.last is not None:
                    scanner.set(s_, m.last, others[s_][0])
            tracker.poll()
            SCANNER.update(source="demo scanner", last_ok=engine.now(), candidates=len(scanner.rows), error=None)
            await asyncio.sleep(float(cfg.movers.scan_interval_s))

    pause = float(cfg.demo.get("halt_pause_s", 300))
    feeds = [demo_feed(broker, s_, px, int(cfg.demo.seed) + i + 1, engine=engine, pause_s=pause)
             for i, (s_, (pc, px)) in enumerate(others.items())]
    await asyncio.gather(demo_feed(broker, symbol, last, int(cfg.demo.seed), engine=engine, pause_s=pause),
                         *feeds, scan_loop(), intel_loop(cfg, engine, intel, tracker, lambda: [symbol]),
                         borrow_loop(cfg, intel, tracker),
                         ui_server(engine, [symbol], tracker), guard_loop(engine, float(cfg.guard.interval_s)),
                         update_watch(), start_scans(cfg, engine, DemoScanSource(engine, int(cfg.demo.seed)), tracker, True))


async def run_paper(cfg, symbol: str) -> None:
    from .broker.ibkr import IBKRPaperAdapter
    from .risk.service import RemoteRiskClient

    broker = IBKRPaperAdapter(cfg)
    await broker.connect()
    risk = RemoteRiskClient(cfg)
    engine = Engine(cfg, broker, risk, EngineStore("data/engine.sqlite"))
    skew = await broker.clock_skew_s()
    broker.subscribe(symbol)
    try:
        engine._m(symbol).daily = await broker.daily_history(symbol)
        engine._m(symbol).seed_history(await broker.intraday_history(symbol))
        engine._m(symbol).multiday = await broker.multiday_history(symbol)
        engine._m(symbol).prev1m = await broker.prev_day_1m(symbol)
        engine._m(symbol).seed_5s(await broker.recent_5s(symbol))
    except Exception:  # noqa: BLE001
        log.exception("history request failed")
    engine.start_day()
    engine.reconcile()
    if skew > float(cfg.ops.max_clock_skew_s):
        engine.ready = False
        engine.alert("critical", None, f"PC clock is {skew:.2f}s off IBKR time: trading blocked. Sync the clock.")
    from .movers import IBKRScanner, MoverStore, MoverTracker
    scanner = IBKRScanner(broker)
    tracker = MoverTracker(cfg, engine, scanner, MoverStore(cfg.movers.db),
                           subscribe=lambda s: None)            # scanner rows are already subscribed

    async def alpaca_fallback():
        """SPEC §11: Alpaca's movers screener when the IBKR scanner fails."""
        a = intel.alpaca
        if a is None or not a.enabled:
            return
        from .alpaca import AlpacaScanner
        sc = AlpacaScanner(a)
        try:
            await asyncio.to_thread(sc.refresh)
        except Exception:  # noqa: BLE001
            log.exception("alpaca scanner failed")
            return
        for row in sc.poll():
            if row.prev_close and row.last / row.prev_close - 1 >= Decimal(str(cfg.movers.watch_pct)):
                broker.subscribe(row.symbol)
                tracker.add_watch(row.symbol, row.prev_close)

    async def scan_loop():
        while True:
            try:
                await scanner.refresh()
                SCANNER.update(source="IBKR top % gainers", last_ok=engine.now(), candidates=len(scanner.candidates), error=None)
            except Exception as e:  # noqa: BLE001 - a failed scan must not stop trading
                log.exception("scanner refresh failed")
                SCANNER.update(source="IBKR top % gainers", error=str(e)[:160])
                await alpaca_fallback()
            for s_, why in list(broker.data_problems.items()):
                if s_ not in data_alerted and s_ in focused:
                    data_alerted.add(s_)
                    engine.alert("critical", s_, f"no real-time market data from IBKR for {s_} ({why[:60]}): no quotes, "
                                 "so entries are blocked. Add a US stock market data subscription and share it with "
                                 "the paper account.")
            m = engine._m(symbol)
            if m.prev_close is None and broker.prev_close(symbol):
                m.set_prev_close(broker.prev_close(symbol))
            tracker.poll()
            await asyncio.sleep(float(cfg.movers.scan_interval_s))

    focused: set = {symbol}
    data_alerted: set = set()

    async def load_daily(s: str) -> None:
        try:
            engine._m(s).daily = await broker.daily_history(s)
        except Exception:  # noqa: BLE001 - the daily tab stays empty; trading is unaffected
            log.exception("daily history failed for %s", s)
        try:
            engine._m(s).multiday = await broker.multiday_history(s)
            engine._m(s).prev1m = await broker.prev_day_1m(s)
            engine._m(s).seed_5s(await broker.recent_5s(s))
        except Exception:  # noqa: BLE001 - the charts then start at today / at the app start
            log.exception("multi-day history failed for %s", s)
        await load_intraday(s)

    async def load_intraday(s: str) -> None:
        try:
            n = engine._m(s).seed_history(await broker.intraday_history(s))
            log.info("loaded %d 1-min bars of today's history for %s", n, s)
        except Exception:  # noqa: BLE001 - levels then start from when the app started
            log.exception("intraday history failed for %s", s)

    from .slots import SlotManager
    slots = SlotManager(broker, int(cfg.data.tbt_slots))
    focus_order: list[str] = [symbol]                    # most recently focused first

    intel = build_intel(cfg, engine, tracker, demo=False)
    intel.focus = focus_order
    if not cfg.sec.get("user_agent"):
        engine.alert("info", None, "SEC filing alerts are off: set sec.user_agent (name + email) in config/local.yaml")
    from .intel import market_bars_for
    try:
        n = intel.label_past_days(market_bars_for(tracker.store, intel.recorder.w))
        if n:
            log.info("labelled %d past mover days", n)
    except Exception:  # noqa: BLE001
        log.exception("labelling past movers failed")

    async def backfill_yesterday():
        """Next-day backfill (SPEC §12): yesterday's movers' full 1-min day from Alpaca, then label them."""
        from .alpaca import backfill
        from .sessions import ET
        import datetime as _dt
        if intel.alpaca is None or not intel.alpaca.enabled:
            return
        rows = tracker.store.db.execute("SELECT day, symbol FROM movers WHERE mover_since IS NOT NULL").fetchall()
        today = engine.clock.to_et(engine.now()).date()
        days: dict = {}
        for day, sym in rows:
            if day and day != str(today):
                days.setdefault(day, []).append(sym)
        for day, syms in sorted(days.items())[-3:]:
            done = intel.recorder.w.query("SELECT COUNT(*) FROM hist_bars WHERE source='alpaca' AND symbol IN (%s)"
                                          % ",".join("?" * len(syms)), tuple(syms))[0][0]
            if not done:
                await asyncio.to_thread(backfill, intel.alpaca, intel.recorder.w, syms, _dt.date.fromisoformat(day), ET)
        intel.label_past_days(market_bars_for(tracker.store, intel.recorder.w))

    def intel_symbols() -> list[str]:
        out = []
        for s_ in focus_order[:2] + list(engine.trades) + [w.symbol for w in sorted(
                tracker.watched.values(), key=lambda w: -w.max_pct) if w.mover_since]:
            if s_ not in out:
                out.append(s_)
        return out

    async def slot_loop():
        """Tick-by-tick slots: open positions, then the focused ticker, then the biggest watched movers."""
        while True:
            try:
                pos = list(engine.trades) + [p for p in broker.positions() if p not in engine.trades]
                others = sorted(tracker.watched, key=lambda w: -tracker.watched[w].max_pct)
                added, removed = slots.update(pos, focus_order[:1], others)
                if added or removed:
                    log.info("tick-by-tick slots: %s", slots.assigned)
            except Exception:  # noqa: BLE001
                log.exception("slot update failed")
            await asyncio.sleep(float(cfg.data.slot_refresh_s))

    def on_focus(s: str) -> None:
        if s in focus_order:
            focus_order.remove(s)
        focus_order.insert(0, s)
        if s not in focused:
            focused.add(s)
            broker.subscribe(s)                          # quotes + tick-by-tick for a ticker you open
            if engine._m(s).prev_close is None:
                tracker.add_watch(s)
        if not engine._m(s).daily:
            asyncio.get_event_loop().create_task(load_daily(s))

    await asyncio.gather(ui_server(engine, [symbol], tracker, on_focus), guard_loop(engine, float(cfg.guard.interval_s)),
                         scan_loop(), slot_loop(), intel_loop(cfg, engine, intel, tracker, intel_symbols),
                         borrow_loop(cfg, intel, tracker),
                         backfill_yesterday(), update_watch(),
                         start_scans(cfg, engine, IBKRScanSource(broker, intel.alpaca), tracker, False),
                         timing_loop(cfg, engine, broker, tracker))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="simulated broker with synthetic prices")
    ap.add_argument("--paper", action="store_true", help="IBKR paper account via IB Gateway on port 4002")
    ap.add_argument("--symbol", default=None)
    ap.add_argument("--config")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    from pathlib import Path
    local = Path(__file__).resolve().parent.parent / "config" / "local.yaml"
    cfg = load_config(a.config or (local if local.exists() else None))
    if a.symbol:
        a.symbol = a.symbol.strip().upper()
    from . import pcinfo
    pcinfo.check("data")
    if a.paper:
        cfg["broker"]["mode"] = "ibkr_paper"
    if a.demo or cfg.broker.mode == "sim":
        asyncio.run(run_demo(cfg, a.symbol or cfg.demo.ticker))
    elif cfg.broker.mode == "ibkr_paper":
        if not a.symbol:
            raise SystemExit("--symbol is required with IBKR paper")
        asyncio.run(run_paper(cfg, a.symbol))
    else:
        raise SystemExit(f"broker.mode {cfg.broker.mode!r} is not allowed (paper only until the go-live gate)")


if __name__ == "__main__":
    main()
