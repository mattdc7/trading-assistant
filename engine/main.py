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
from .models import EntryPreview, Rejection, Side

log = logging.getLogger("engine")
WS_PORT = 8766


# ------------------------------------------------------------------ demo price feed
async def demo_feed(broker, symbol: str, start: Decimal, seed: int, quotes: bool = True) -> None:
    """Random walk with bursts, printed as trades and a 1-2 cent spread."""
    rnd = random.Random(seed)
    px = float(start)
    drift = 0.0
    while True:
        if rnd.random() < 0.01:
            drift = rnd.choice([-1, 1]) * rnd.uniform(0.0005, 0.002)
        drift *= 0.995
        px = max(0.5, px * (1 + drift + rnd.gauss(0, 0.0012)))
        p = Decimal(f"{px:.2f}")
        spread = Decimal(rnd.choice(["0.01", "0.01", "0.02"]))
        broker.print_trade(symbol, p, rnd.randint(1, 30) * 100, ts=time.time())
        if quotes:
            broker.set_quote(symbol, p, p + spread, ts=time.time())
        await asyncio.sleep(0.25)


def seed_history(broker, symbol: str, start: Decimal, seed: int, minutes: int = 90) -> None:
    rnd = random.Random(seed + 1)
    now = time.time()
    px = float(start) * 0.8
    for i in range(minutes * 12):
        px = max(0.5, px * (1 + 0.0002 + rnd.gauss(0, 0.002)))
        broker.print_trade(symbol, Decimal(f"{px:.2f}"), rnd.randint(1, 30) * 100, ts=now - (minutes * 60) + i * 5)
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
    return out


def handle_command(engine: Engine, msg: dict) -> dict:
    sym = msg.get("symbol")
    c = msg.get("cmd")
    if c == "level":
        engine.set_level(sym, msg.get("price"))
        return {"ok": True, "info": "risk level cleared" if msg.get("price") is None else f"risk level {msg.get('price')}"}
    if c == "level_key":
        m = engine._m(sym)
        k = msg["key"]
        val = {"Q": m.hod or m.pm_high or m.ah_high, "W": m.pm_high, "E": m.bars_1m.last_completed and m.bars_1m.last_completed.h,
               "Z": m.lod or m.pm_low or m.ah_low, "X": m.pm_low, "C": m.bars_1m.last_completed and m.bars_1m.last_completed.l}[k]
        if val is None:
            return {"ok": False, "error": f"no {dict(Q='HOD', W='PM high', E='1-min high', Z='LOD', X='PM low', C='1-min low')[k]} yet this session"}
        if sym in engine.trades:
            tr = engine.trades[sym]
            top = k in "QWE"
            if top != (tr.side is Side.SHORT):
                return {"ok": False, "error": "that level key is for the other side"}
            err = engine.move_stop(sym, val)
            return {"ok": err is None, "error": err}
        engine.set_level(sym, val)
        return {"ok": True, "info": f"risk level {val}"}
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
        err = engine.move_stop(sym, msg["price"]) if "price" in msg else engine.stop_to(sym, msg["which"])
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
        clients[ws] = symbols[0]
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
                                           "movers": mv, "update_available": UPDATE["available"],
                                           "alerts": alerts}, default=str)
                try:
                    await ws.send(cache[s])
                except Exception:  # noqa: BLE001
                    clients.pop(ws, None)

    async with websockets.serve(handler, "127.0.0.1", WS_PORT):
        await pusher()


UPDATE = {"available": False}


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


# ------------------------------------------------------------------ entry points
async def run_demo(cfg, symbol: str) -> None:
    from .broker.sim import SimBroker
    from .movers import MoverStore, MoverTracker, SimScanner
    from .risk.core import RiskEngine, RiskStore
    from .risk.service import LocalRiskClient

    broker = SimBroker(cfg, auto=True, net_liq=str(cfg.broker.sim.net_liq_previous_close),
                       buying_power=str(cfg.broker.sim.buying_power))
    broker.shortable[symbol] = 1_000_000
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
    engine.start_day()
    engine.reconcile()
    engine.alert("info", None, "DEMO MODE: simulated broker and synthetic prices. No orders reach IBKR.")

    async def scan_loop():
        while True:
            for s_ in others:
                m = engine._m(s_)
                if m.last is not None:
                    scanner.set(s_, m.last, others[s_][0])
            tracker.poll()
            await asyncio.sleep(float(cfg.movers.scan_interval_s))

    feeds = [demo_feed(broker, s_, px, int(cfg.demo.seed) + i + 1)
             for i, (s_, (pc, px)) in enumerate(others.items())]
    await asyncio.gather(demo_feed(broker, symbol, last, int(cfg.demo.seed)), *feeds, scan_loop(),
                         ui_server(engine, [symbol], tracker), guard_loop(engine, float(cfg.guard.interval_s)),
                         update_watch())


async def run_paper(cfg, symbol: str) -> None:
    from .broker.ibkr import IBKRPaperAdapter
    from .risk.service import RemoteRiskClient

    broker = IBKRPaperAdapter(cfg)
    await broker.connect()
    risk = RemoteRiskClient(cfg)
    engine = Engine(cfg, broker, risk, EngineStore("data/engine.sqlite"))
    skew = await broker.clock_skew_s()
    broker.subscribe(symbol)
    engine.start_day()
    engine.reconcile()
    if skew > float(cfg.ops.max_clock_skew_s):
        engine.ready = False
        engine.alert("critical", None, f"PC clock is {skew:.2f}s off IBKR time: trading blocked. Sync the clock.")
    from .movers import IBKRScanner, MoverStore, MoverTracker
    scanner = IBKRScanner(broker)
    tracker = MoverTracker(cfg, engine, scanner, MoverStore(cfg.movers.db),
                           subscribe=lambda s: None)            # scanner rows are already subscribed

    async def scan_loop():
        while True:
            try:
                await scanner.refresh()
            except Exception:  # noqa: BLE001 - a failed scan must not stop trading
                log.exception("scanner refresh failed")
            m = engine._m(symbol)
            if m.prev_close is None and broker.prev_close(symbol):
                m.set_prev_close(broker.prev_close(symbol))
            tracker.poll()
            await asyncio.sleep(float(cfg.movers.scan_interval_s))

    focused: set = {symbol}

    def on_focus(s: str) -> None:
        if s not in focused:
            focused.add(s)
            broker.subscribe(s)                          # quotes + tick-by-tick for a ticker you open
            if engine._m(s).prev_close is None:
                tracker.add_watch(s)

    await asyncio.gather(ui_server(engine, [symbol], tracker, on_focus), guard_loop(engine, float(cfg.guard.interval_s)),
                         scan_loop(), update_watch())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="simulated broker with synthetic prices")
    ap.add_argument("--paper", action="store_true", help="IBKR paper account via IB Gateway on port 4002")
    ap.add_argument("--symbol", default=None)
    ap.add_argument("--config")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    cfg = load_config(a.config)
    if a.symbol:
        a.symbol = a.symbol.strip().upper()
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
