"""Mover scoring against comparable past movers (SPEC §11). Decision support, not a prediction.

- Features are recorded for each mover when it first becomes a mover, and refreshed when scored.
- Outcome labels are computed from the stored 1-min bars once the day is over.
- A current mover is compared with past movers by nearest neighbours over the criteria both have (each criterion
  turned into a percentile among past movers, so different units compare fairly). Missing values are shown as
  "missing" and lower the confidence.
- Output: a percentile per criterion, continuation and fade probabilities on the threshold grid with N comparable
  movers and a confidence level, which criteria drove the result, and a small-sample flag.
"""
from __future__ import annotations

import bisect
import json
import sqlite3
from dataclasses import dataclass

NUMERIC = ["pct_up", "price", "shares_out", "turnover", "mcap", "volume", "dollar_volume", "run_day", "run_pct",
           "retrace", "ext_vwap", "minutes", "dilution", "earnings_days"]
CATEGORICAL = ["catalyst", "session", "sympathy"]
LABELS = {"fade": ["fade_hod_10", "fade_hod_20", "fade_hod_30", "fade_hod_40", "fade_hod_50", "fade_hod_60",
                   "fade_pm_10", "fade_pm_20", "fade_pm_30", "fade_pm_40", "fade_pm_50", "fade_pm_60"],
          "continuation": ["cont_pm_10", "cont_pm_25", "cont_pm_50", "cont_pm_100"],
          "day": ["day_strong_continuation", "day_continuation", "day_fade"]}


# ---------------------------------------------------------------------- outcome labels
def label_day(bars: list[tuple], prev_close: float, prev_high: float | None, pm_end: int, reg_end: int) -> dict:
    """bars: the day's 1-min bars [(t, o, h, l, c, v)] (4:00-20:00). pm_end / reg_end: epoch of 9:30 and 16:00.

    Day label: close above the previous session's high = strong continuation; above the previous close =
    continuation; below it = fade. Path outcomes over the rest of the day: drops from the PM high and from HOD
    at 10-60%, and extensions above the PM high of 10/25/50/100%."""
    if not bars:
        return {}
    bars = sorted(bars)
    out: dict = {}
    reg = [b for b in bars if pm_end <= b[0] < reg_end]
    close = float(reg[-1][4]) if reg else float(bars[-1][4])
    out["day_strong_continuation"] = bool(prev_high is not None and close > prev_high)
    out["day_continuation"] = close > prev_close
    out["day_fade"] = close < prev_close
    pm = [b for b in bars if b[0] < pm_end]
    if pm:
        i = max(range(len(pm)), key=lambda k: pm[k][2])
        pmh = float(pm[i][2])
        after = bars[i + 1:]
        low_after = min((float(b[3]) for b in after), default=pmh)
        high_after = max((float(b[2]) for b in bars if b[0] >= pm_end), default=pmh)
        for x in (10, 20, 30, 40, 50, 60):
            out[f"fade_pm_{x}"] = (pmh - low_after) / pmh >= x / 100
        for x in (10, 25, 50, 100):
            out[f"cont_pm_{x}"] = high_after / pmh - 1 >= x / 100
    if reg:
        j = max(range(len(reg)), key=lambda k: reg[k][2])
        hod = float(reg[j][2])
        low_after = min((float(b[3]) for b in bars if b[0] > reg[j][0]), default=hod)
        for x in (10, 20, 30, 40, 50, 60):
            out[f"fade_hod_{x}"] = (hod - low_after) / hod >= x / 100
    return out


# ---------------------------------------------------------------------- storage
class MoverHistory:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS mover_features (day TEXT, symbol TEXT, body TEXT, PRIMARY KEY (day, symbol));
            CREATE TABLE IF NOT EXISTS mover_outcomes (day TEXT, symbol TEXT, body TEXT, PRIMARY KEY (day, symbol));
        """)

    def save_features(self, day: str, symbol: str, feats: dict) -> None:
        self.db.execute("INSERT OR REPLACE INTO mover_features VALUES (?,?,?)", (day, symbol, json.dumps(feats)))

    def save_outcome(self, day: str, symbol: str, labels: dict) -> None:
        self.db.execute("INSERT OR REPLACE INTO mover_outcomes VALUES (?,?,?)", (day, symbol, json.dumps(labels)))

    def labelled(self, before_day: str | None = None) -> list[tuple[dict, dict]]:
        q = ("SELECT f.body, o.body FROM mover_features f JOIN mover_outcomes o USING (day, symbol)"
             + (" WHERE f.day < ?" if before_day else ""))
        rows = self.db.execute(q, (before_day,) if before_day else ()).fetchall()
        return [(json.loads(a), json.loads(b)) for a, b in rows]

    def unlabelled_days(self, before_day: str) -> list[tuple[str, str]]:
        return self.db.execute("SELECT f.day, f.symbol FROM mover_features f LEFT JOIN mover_outcomes o "
                               "USING (day, symbol) WHERE o.body IS NULL AND f.day < ?", (before_day,)).fetchall()

    def features(self, day: str, symbol: str) -> dict | None:
        r = self.db.execute("SELECT body FROM mover_features WHERE day=? AND symbol=?", (day, symbol)).fetchone()
        return json.loads(r[0]) if r else None


# ---------------------------------------------------------------------- scoring
@dataclass
class Score:
    n_past: int
    k: int
    probabilities: dict          # label -> probability among the k nearest
    base_rates: dict             # label -> probability among all past movers
    percentiles: dict            # criterion -> percentile (0-100) or "missing"
    drivers: list                # [(criterion, label, rate in its bucket, base rate)]
    confidence: str
    small_sample: bool
    missing: list

    def to_json(self) -> dict:
        r = lambda x: None if x is None else round(x, 2)
        return {"n": self.n_past, "k": self.k, "confidence": self.confidence, "small_sample": self.small_sample,
                "probabilities": {k: r(v) for k, v in self.probabilities.items()},
                "base_rates": {k: r(v) for k, v in self.base_rates.items()},
                "percentiles": self.percentiles, "missing": self.missing,
                "drivers": [{"criterion": c, "label": l, "rate": r(a), "base": r(b)} for c, l, a, b in self.drivers]}


def _pct(sorted_vals: list[float], v: float) -> float:
    if not sorted_vals:
        return 50.0
    lo = bisect.bisect_left(sorted_vals, v)
    hi = bisect.bisect_right(sorted_vals, v)
    return 100.0 * (lo + hi) / 2 / len(sorted_vals)


def score(current: dict, past: list[tuple[dict, dict]], k: int = 25, min_n: int = 20) -> Score:
    labels = [l for group in LABELS.values() for l in group]
    cols = {c: sorted(float(f[c]) for f, _ in past if f.get(c) is not None) for c in NUMERIC}
    missing = [c for c in NUMERIC + CATEGORICAL if current.get(c) is None]
    percentiles = {c: ("missing" if current.get(c) is None else round(_pct(cols[c], float(current[c]))))
                   for c in NUMERIC}
    base = {l: _rate([o for _, o in past], l) for l in labels}
    if not past:
        return Score(0, 0, {l: None for l in labels}, base, percentiles, [], "none", True, missing)

    def dist(f: dict) -> float:
        d = n = 0.0
        for c in NUMERIC:
            a, b = current.get(c), f.get(c)
            if a is None or b is None:
                continue
            d += abs(_pct(cols[c], float(a)) - _pct(cols[c], float(b))) / 100
            n += 1
        for c in CATEGORICAL:
            a, b = current.get(c), f.get(c)
            if a is None or b is None:
                continue
            d += 0.0 if a == b else 0.5
            n += 1
        return d / n if n else 1.0

    ranked = sorted(past, key=lambda fo: dist(fo[0]))
    kk = min(k, len(ranked))
    near = ranked[:kk]
    probs = {l: _rate([o for _, o in near], l) for l in labels}
    # drivers: criteria whose bucket (same tercile as now) shifts the main outcomes most from the base rate
    drivers = []
    for c in NUMERIC:
        v = current.get(c)
        if v is None or len(cols[c]) < 9:
            continue
        p = _pct(cols[c], float(v))
        bucket = [o for f, o in past if f.get(c) is not None and abs(_pct(cols[c], float(f[c])) - p) <= 100 / 6]
        if len(bucket) < 5:
            continue
        for l in ("day_fade", "day_continuation", "fade_hod_30", "cont_pm_25"):
            a, b = _rate(bucket, l), base.get(l)
            if a is not None and b is not None:
                drivers.append((c, l, a, b))
    drivers.sort(key=lambda x: -abs(x[2] - x[3]))
    small = len(past) < min_n
    avg_d = sum(dist(f) for f, _ in near) / kk
    have = len(NUMERIC) + len(CATEGORICAL) - len(missing)
    conf = "low" if small or avg_d > 0.35 or have < 6 else "medium" if len(past) < 100 or avg_d > 0.2 else "high"
    return Score(len(past), kk, probs, base, percentiles, drivers[:4], conf, small, missing)


def _rate(outcomes: list[dict], label: str) -> float | None:
    vals = [bool(o[label]) for o in outcomes if label in o]
    return sum(vals) / len(vals) if vals else None
