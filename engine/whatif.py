"""Marked R vs R actually got, and what-if timing (trader request 2026-12-25).

For every closed trade the app keeps the 1-minute bars from 30 minutes before the entry to 60 minutes after the
exit (`trade_bars`), then replays fixed rules on all trades alike, so the comparison is fair (the best possible
exit is only known afterwards; it is shown separately and labelled hindsight):

exits (same entry, same original stop):
    fixed targets 1R, 2R, 2.5R, 3R: whichever of target or stop the bars touch first (a bar touching both counts
    as the stop); still open 60 minutes after the actual exit -> out at that close
    closing 1, 2, 5, 15 minutes sooner or later: that minute's close; a later exit ends at the stop if price hit it
entries (same exit, same stop price):
    entering 1, 2, 5 minutes sooner or later: that minute's close; the stop distance changes, so R and the share
    count change too (risk in dollars stays the same). A sooner entry that the stop would have hit before the real
    entry is a full loss; a later entry past the stop or after the exit is a missed trade (not counted).

Everything is after costs: the trade's own costs in R (same dollar risk -> same cost in R) come off each scenario.
Below `min_trades` trades the tab says "not enough data".
"""
from __future__ import annotations

import json

SCHEMA = """CREATE TABLE IF NOT EXISTS trade_bars (symbol TEXT, t INTEGER, o REAL, h REAL, l REAL, c REAL,
            PRIMARY KEY (symbol, t))"""
BEFORE_S, AFTER_S = 1800, 3600
EXIT_MIN = (-15, -5, -2, -1, 1, 2, 5, 15)
ENTRY_MIN = (-5, -2, -1, 1, 2, 5)
TARGETS = (1.0, 2.0, 2.5, 3.0)


class PathRecorder:
    """Saves each completed 1-minute bar of a ticker with an open trade, or one closed in the last hour, plus the
    30 minutes before a trade's entry (from memory) when the trade opens."""

    def __init__(self, engine, db):
        self.engine, self.db = engine, db
        db.execute(SCHEMA)
        self._seen: dict[str, int] = {}
        self._backfilled: set[str] = set()
        engine.trade_hooks.append(self.on_trade)

    def _active(self, sym: str) -> bool:
        tr = self.engine.trades.get(sym)
        if tr is not None and tr.held:
            return True
        now = self.engine.now()
        return any(j.get("symbol") == sym and now - float(j.get("ts") or 0) <= AFTER_S for j in self.engine.journal[-50:])

    def on_trade(self, sym: str, ts: float, price) -> None:
        m = self.engine._m(sym)
        bars = m.bars_1m.bars
        if not bars or self._seen.get(sym) == bars[-1].t or not self._active(sym):
            return
        self._seen[sym] = bars[-1].t
        tr = self.engine.trades.get(sym)
        key = f"{sym}|{tr.trade_id if tr else ''}"
        rows = bars[-1:]
        if tr is not None and key not in self._backfilled:
            self._backfilled.add(key)
            rows = [b for b in bars[-60:] if b.t >= (tr.opened_ts or ts) - BEFORE_S]
        self.db.executemany("INSERT OR REPLACE INTO trade_bars VALUES (?,?,?,?,?,?)",
                            [(sym, int(b.t), float(b.o), float(b.h), float(b.l), float(b.c)) for b in rows])


def bars_for(db, sym: str, t0: float, t1: float) -> list[tuple]:
    try:
        return db.execute("SELECT t, o, h, l, c FROM trade_bars WHERE symbol=? AND t>=? AND t<=? ORDER BY t",
                          (sym, int(t0) - 60, int(t1))).fetchall()
    except Exception:  # noqa: BLE001 - table not there yet
        return []


def _close_at(bars, t):
    """Close of the minute containing t (or the last bar before it)."""
    best = None
    for b in bars:
        if b[0] <= t:
            best = b
        else:
            break
    return None if best is None else best[4]


def replay(trade: dict, bars: list[tuple]) -> dict:
    """R (before costs) for each scenario of one trade. trade: side, avg, exit_avg, risk_level, opened_ts, ts."""
    sign = 1 if trade["side"] == "long" else -1
    entry, stop = float(trade["avg"]), float(trade["risk_level"])
    r = abs(entry - stop)
    t_in, t_out = float(trade.get("opened_ts") or trade["ts"]), float(trade["ts"])
    exit_px = float(trade["exit_avg"]) if trade.get("exit_avg") else None
    if not r or exit_px is None or not bars:
        return {}
    after = [b for b in bars if b[0] + 60 > t_in]          # from the entry minute on
    hit_stop = lambda b, s=stop: (b[3] <= s) if sign > 0 else (b[2] >= s)   # noqa: E731
    out: dict[str, float | None] = {}
    # the best price between entry and exit (profit given back) and in the hour after the exit, up to the stop
    # (left early) -- e.g. in at 1, out at 1.5, price reached 2 before the exit or after it
    held = [b for b in after if b[0] < t_out]
    if held:
        best = max(b[2] for b in held) if sign > 0 else min(b[3] for b in held)
        out["_best_before"] = sign * (best - entry) / r
    post, best_after = [b for b in after if t_out - 60 < b[0] <= t_out + AFTER_S], None
    for b in post:
        if hit_stop(b):
            break
        px = b[2] if sign > 0 else b[3]
        best_after = px if best_after is None else (max(best_after, px) if sign > 0 else min(best_after, px))
    if best_after is not None:
        out["_best_after"] = sign * (best_after - entry) / r
    # fixed targets
    for k in TARGETS:
        tgt = entry + sign * k * r
        res = None
        for b in after:
            if b[0] > t_out + AFTER_S:
                break
            if hit_stop(b):
                res = -1.0
                break
            if (b[2] >= tgt) if sign > 0 else (b[3] <= tgt):
                res = k
                break
        if res is None:
            last = [b for b in after if b[0] <= t_out + AFTER_S]
            res = sign * (last[-1][4] - entry) / r if last else None
        out[f"exit at {k:g}R"] = res
    # exit sooner / later
    for mn in EXIT_MIN:
        t = t_out + 60 * mn
        if t <= t_in:
            out[f"exit {abs(mn)} min {'sooner' if mn < 0 else 'later'}"] = None
            continue
        if mn > 0:
            path = [b for b in after if t_out - 60 < b[0] <= t]
            if any(hit_stop(b) for b in path):
                out[f"exit {mn} min later"] = -1.0
                continue
        px = _close_at(bars, t)
        out[f"exit {abs(mn)} min {'sooner' if mn < 0 else 'later'}"] = None if px is None else sign * (px - entry) / r
    # enter sooner / later (same exit price and stop price)
    for mn in ENTRY_MIN:
        t = t_in + 60 * mn
        name = f"enter {abs(mn)} min {'sooner' if mn < 0 else 'later'}"
        px = _close_at(bars, t)
        if px is None or (mn > 0 and t >= t_out):
            out[name] = None                                 # no data, or the trade was already over: missed
            continue
        d = sign * (px - stop)
        if d <= 0:
            out[name] = None if mn > 0 else -1.0             # later: price already past the stop (missed)
            continue
        if mn < 0 and any(hit_stop(b) for b in bars if t < b[0] < t_in):
            out[name] = -1.0                                 # the stop was hit before the real entry
            continue
        out[name] = sign * (exit_px - px) / d
    return out


def summary(rows: list[dict], db, min_trades: int = 20) -> dict:
    """rows: closed trades (with net, net_r, realized, r, shares). Returns marked vs actual and the scenarios."""
    trades = []
    for j in rows:
        risk = float(j.get("r") or 0) * int(j.get("shares") or 0)
        if not risk or j.get("net_r") in (None, ""):
            continue
        cost_r = (float(j.get("realized") or 0) - float(j["net"])) / risk      # costs, locates, borrow in R
        t_in, t_out = float(j.get("opened_ts") or j["ts"]), float(j["ts"])
        sc = replay(j, bars_for(db, j["symbol"], t_in - BEFORE_S, t_out + AFTER_S))
        gross_r = float(j["net_r"]) + cost_r
        bb, ba = sc.pop("_best_before", None), sc.pop("_best_after", None)
        trades.append({"id": j.get("trade_id"), "symbol": j["symbol"], "side": j.get("side"), "ts": t_out,
                       "actual_r": float(j["net_r"]), "marked_r": None if j.get("marked_r") in (None, "") else float(j["marked_r"]),
                       "best_r": None if j.get("mfe_r") in (None, "") else float(j["mfe_r"]) - cost_r,
                       "gave_back_r": None if bb is None else max(0.0, bb - gross_r),
                       "left_r": None if ba is None else max(0.0, ba - gross_r),
                       "best_before_r": None if bb is None else bb - cost_r, "best_after_r": None if ba is None else ba - cost_r,
                       "scen": {k: (None if v is None else v - cost_r) for k, v in sc.items()}})
    n = len(trades)
    act = [t["actual_r"] for t in trades]
    rate = lambda xs: (sum(1 for x in xs if x > 0) / len(xs)) if xs else None   # noqa: E731
    mean = lambda xs: (sum(xs) / len(xs)) if xs else None                        # noqa: E731
    marked = [t for t in trades if t["marked_r"] is not None]
    scen_names = sorted({k for t in trades for k in t["scen"]}, key=_order)
    scenarios = []
    for k in scen_names:
        pairs = [(t["scen"][k], t["actual_r"]) for t in trades if t["scen"].get(k) is not None]
        xs = [p[0] for p in pairs]
        base = [p[1] for p in pairs]
        scenarios.append({"name": k, "trades": len(xs), "missed": n - len(xs),
                          "win_rate": rate(xs), "avg_r": mean(xs),
                          "d_win_rate": None if not xs else rate(xs) - rate(base),
                          "d_avg_r": None if not xs else mean(xs) - mean(base)})
    return {"trades": n, "enough": n >= min_trades, "min_trades": min_trades,
            "actual": {"win_rate": rate(act), "avg_r": mean(act)},
            "marked": {"trades": len(marked), "avg_marked_r": mean([t["marked_r"] for t in marked]),
                       "avg_actual_r": mean([t["actual_r"] for t in marked]),
                       "reached": rate([1 if (t["best_r"] or -9) >= t["marked_r"] else -1 for t in marked]),
                       "avg_shortfall_r": mean([t["marked_r"] - t["actual_r"] for t in marked])},
            "gave_back_avg_r": mean([t["gave_back_r"] for t in trades if t["gave_back_r"] is not None]),
            "left_avg_r": mean([t["left_r"] for t in trades if t["left_r"] is not None]),
            "better_before": sum(1 for t in trades if (t["gave_back_r"] or 0) > max(t["left_r"] or 0, 0.05)),
            "better_after": sum(1 for t in trades if (t["left_r"] or 0) > max(t["gave_back_r"] or 0, 0.05)),
            "hindsight_best_avg_r": mean([t["best_r"] for t in trades if t["best_r"] is not None]),
            "scenarios": scenarios,
            "per_trade": [{k: v for k, v in t.items() if k != "scen"} for t in trades[-200:]]}


def _order(name: str) -> tuple:
    kind = 0 if name.startswith("exit at") else 1 if name.startswith("exit") else 2
    try:
        num = float(name.split()[1 if kind else 2].rstrip("R"))
    except (ValueError, IndexError):
        num = 0.0
    sign = -1 if "sooner" in name else 1
    return (kind, sign * num)


def dumps(x) -> str:
    return json.dumps(x)
