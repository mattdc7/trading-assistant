"""Macro signals: direction-change alerts over minutes to hours (SPEC §9). [PLACEHOLDER thresholds]

Inputs, checked on every completed 1-min candle:
- cumulative delta turning over 5, 15 and 30 minutes (this window's delta has the opposite sign of the one before,
  and is at least `delta_min_share` of the window's volume)
- lower highs and lower lows (or higher highs and higher lows) on 1-min and 5-min candles
- VWAP lost or reclaimed; 9-period EMA (1-min) lost or reclaimed
- a failed HOD test (from the micro signals)
- falling volume on rallies (3 rising candles on shrinking volume), or on drops

When at least `min_inputs` inputs point the same way on one candle, a direction-change alert fires (at most once
per `cooldown_s` per direction). Every input is also written to the signal log.
"""
from __future__ import annotations

from dataclasses import dataclass, field


def _ema(values: list[float], n: int) -> list[float]:
    if not values:
        return []
    k = 2 / (n + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def _agg5(bars: list) -> list[tuple[int, float, float, float, float, int]]:
    out: dict[int, list] = {}
    for b in bars:
        t = b.t - b.t % 300
        x = out.get(t)
        if x is None:
            out[t] = [t, float(b.o), float(b.h), float(b.l), float(b.c), int(b.v)]
        else:
            x[2], x[3], x[4], x[5] = max(x[2], float(b.h)), min(x[3], float(b.l)), float(b.c), x[5] + int(b.v)
    return [tuple(v) for _, v in sorted(out.items())]


def _stairs(hl: list[tuple[float, float]], n: int = 3) -> int:
    """-1: the last n candles made lower highs and lower lows; +1: higher highs and higher lows; else 0."""
    if len(hl) < n:
        return 0
    t = hl[-n:]
    if all(t[i + 1][0] < t[i][0] and t[i + 1][1] < t[i][1] for i in range(n - 1)):
        return -1
    if all(t[i + 1][0] > t[i][0] and t[i + 1][1] > t[i][1] for i in range(n - 1)):
        return 1
    return 0


@dataclass
class MacroState:
    last_alert: dict = field(default_factory=dict)    # direction -> ts
    last_bar: int = -1


def evaluate(bars_1m: list, flow_1m: list, vwap: float | None, failed_test: bool, cfg=None) -> list[tuple[int, str]]:
    """[(direction, reason)] for the latest completed candle. direction -1 = turning down, +1 = turning up.
    bars_1m: completed 1-min bars (o/h/l/c/v/t); flow_1m: completed 1-min FlowBars (buy/sell/delta)."""
    c = cfg.get("macro", {}) if cfg is not None else {}
    share = float(c.get("delta_min_share", 0.10))
    out: list[tuple[int, str]] = []
    # cumulative delta turning
    for n in (5, 15, 30):
        if len(flow_1m) >= 2 * n:
            cur, prev = flow_1m[-n:], flow_1m[-2 * n:-n]
            dc, dp = sum(b.delta for b in cur), sum(b.delta for b in prev)
            vol = sum(b.v for b in cur) or 1
            if abs(dc) / vol >= share and dc * dp < 0:
                out.append((1 if dc > 0 else -1, f"cumulative delta turned {'up' if dc > 0 else 'down'} over {n} min"))
    # stair-steps on 1-min and 5-min
    s1 = _stairs([(float(b.h), float(b.l)) for b in bars_1m])
    if s1:
        out.append((s1, "lower highs and lower lows (1-min)" if s1 < 0 else "higher highs and higher lows (1-min)"))
    b5 = _agg5(bars_1m)
    if b5 and bars_1m and (bars_1m[-1].t + 60) % 300 == 0:        # only when a 5-min candle just completed
        s5 = _stairs([(x[2], x[3]) for x in b5])
        if s5:
            out.append((s5, "lower highs and lower lows (5-min)" if s5 < 0 else "higher highs and higher lows (5-min)"))
    # VWAP and EMA crosses
    if len(bars_1m) >= 2:
        c0, c1 = float(bars_1m[-2].c), float(bars_1m[-1].c)
        if vwap is not None:
            if c0 >= vwap > c1:
                out.append((-1, "lost VWAP"))
            elif c0 <= vwap < c1:
                out.append((1, "reclaimed VWAP"))
        closes = [float(b.c) for b in bars_1m[-60:]]
        e = _ema(closes, int(c.get("ema_period", 9)))
        if len(e) >= 2:
            if closes[-2] >= e[-2] and closes[-1] < e[-1]:
                out.append((-1, f"lost the {int(c.get('ema_period', 9))} EMA (1-min)"))
            elif closes[-2] <= e[-2] and closes[-1] > e[-1]:
                out.append((1, f"reclaimed the {int(c.get('ema_period', 9))} EMA (1-min)"))
    if failed_test:
        out.append((-1, "failed HOD test"))
    # falling volume on rallies / drops
    if len(bars_1m) >= 3:
        t = bars_1m[-3:]
        up = all(float(b.c) > float(b.o) for b in t) and t[2].c > t[1].c > t[0].c
        dn = all(float(b.c) < float(b.o) for b in t) and t[2].c < t[1].c < t[0].c
        shrinking = t[2].v < t[1].v < t[0].v
        if up and shrinking:
            out.append((-1, "rally on falling volume"))
        elif dn and shrinking:
            out.append((1, "drop on falling volume"))
    return out


class Macro:
    """Per-ticker macro watcher. on_bar() after each completed 1-min candle -> alert text or None."""

    def __init__(self, cfg=None):
        self.cfg = cfg
        self.state: dict[str, MacroState] = {}
        self.latest: dict[str, list[tuple[int, str]]] = {}

    def on_bar(self, sym: str, ts: float, bars_1m: list, flow_1m: list, vwap, failed_test: bool) -> str | None:
        st = self.state.setdefault(sym, MacroState())
        if not bars_1m or bars_1m[-1].t == st.last_bar:
            return None
        st.last_bar = bars_1m[-1].t
        sig = evaluate(bars_1m, flow_1m, None if vwap is None else float(vwap), failed_test, self.cfg)
        self.latest[sym] = sig
        c = self.cfg.get("macro", {}) if self.cfg is not None else {}
        need = int(c.get("min_inputs", 2))
        cool = float(c.get("cooldown_s", 300))
        for d in (-1, 1):
            reasons = [r for x, r in sig if x == d]
            if len(reasons) >= need and ts - st.last_alert.get(d, -1e9) >= cool:
                st.last_alert[d] = ts
                return f"direction change {'DOWN' if d < 0 else 'UP'}? " + ", ".join(reasons)
        return None
