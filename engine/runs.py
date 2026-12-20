"""Multi-day runs (SPEC §11).

- A run starts on a mover day (a close or high at least `mover_pct` above the previous close).
- Base: the close before Day 1. Run %: price / base - 1 (compounded day returns are the same thing).
- Tracked: day count (red days included), run high, drawdown from the run high.
- End of run: a close that gives back 50% of the total gain (run high vs base), or 3 consecutive red days.
- Intraday, a 50% retracement only raises a "run may be over" warning.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class RunState:
    start_day: int                 # epoch of Day 1
    base: float
    day: int                       # Day N (today counts once it trades)
    run_high: float
    last_close: float
    red_streak: int = 0
    ended: str | None = None

    def to_json(self, price: float | None = None) -> dict:
        p = price if price is not None else self.last_close
        hi = max(self.run_high, p)
        gain = hi - self.base
        retrace = (hi - p) / gain if gain > 0 else 0.0
        warning = "run may be over (50% retrace)" if gain > 0 and retrace >= 0.5 else None
        return {"day": self.day, "base": self.base, "run_pct": p / self.base - 1 if self.base else 0.0,
                "run_high": hi, "drawdown": (hi - p) / hi if hi else 0.0, "retrace": retrace,
                "red_streak": self.red_streak, "ended": self.ended, "warning": warning}


def run_state(daily: list[dict], mover_pct: float = 0.30, today_counts: bool = True) -> RunState | None:
    """The run in progress at the end of `daily` (oldest first, prior days only), or None.

    today_counts: today is Day N+1 of a run still open at yesterday's close."""
    run: RunState | None = None
    prev = None
    for b in daily:
        c, h = float(b["close"]), float(b["high"])
        if prev is not None:
            pc = float(prev["close"])
            if run is None or run.ended:
                if pc > 0 and max(c, h) / pc - 1 >= mover_pct:
                    run = RunState(b["time"], pc, 1, h, c, 0 if c >= pc else 1)
            else:
                run.day += 1
                run.run_high = max(run.run_high, h)
                run.red_streak = run.red_streak + 1 if c < pc else 0
                run.last_close = c
                gain = run.run_high - run.base
                if gain > 0 and (run.run_high - c) / gain >= 0.5:
                    run.ended = "closed 50% off the run's gain"
                elif run.red_streak >= 3:
                    run.ended = "3 red days in a row"
            if run is not None and run.day == 1 and run.start_day == b["time"]:
                run.last_close = c
        prev = b
    if run is None or run.ended:
        return None
    if today_counts:
        run.day += 1
    return run


def current_run(daily: list[dict], prev_close, last, day_high=None, mover_pct: float = 0.30) -> dict | None:
    """Run context for the HUD and the scorer: a run carried in from earlier days, or Day 1 today."""
    r = run_state(daily, mover_pct)
    p = None if last is None else float(last)
    if r is not None:
        if day_high is not None:
            r.run_high = max(r.run_high, float(day_high))
        return r.to_json(p)
    if prev_close and p is not None:
        pc = float(prev_close)
        hi = max(p, float(day_high)) if day_high is not None else p
        if pc > 0 and hi / pc - 1 >= mover_pct:
            return RunState(0, pc, 1, hi, p).to_json(p)
    return None
