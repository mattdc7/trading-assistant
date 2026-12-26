import datetime as dt

from engine.daytiming import DayTiming, fmt, timing
from engine.sessions import ET


def day_bars(day, low_at, high_at, base=5.0):
    """09:30-16:00 one-minute bars, flat at base with a dip to 4.0 at low_at and a spike to 6.5 at high_at."""
    out = []
    t = dt.datetime.combine(day, dt.time(9, 30), ET)
    while t.time() < dt.time(16, 0):
        hm = t.strftime("%H:%M")
        lo = 4.0 if hm == low_at else base - 0.05
        hi = 6.5 if hm == high_at else base + 0.05
        out.append((int(t.timestamp()), base, hi, lo, base))
        t += dt.timedelta(minutes=1)
    return out


def test_timing_of_one_day():
    t = timing(day_bars(dt.date(2026, 12, 21), "10:00", "11:30"))
    assert t["low_first"] == 1 and t["minutes"] == 90 and t["lod"] == 4.0 and t["hod"] == 6.5


def test_stats_medians_order_and_drift(tmp_path):
    d = DayTiming(tmp_path / "t.sqlite", min_days=5)
    start = dt.date(2026, 11, 2)
    k = 0
    for i in range(14):
        day = start + dt.timedelta(days=i)
        if day.weekday() >= 5:
            continue
        low = f"10:{k:02d}"                                     # the low drifts a minute later each date
        d.add(day.isoformat(), "AAA", day_bars(day, low, "11:30"), "test")
        k += 1
    d.add("2026-11-20", "BBB", day_bars(dt.date(2026, 11, 20), "15:00", "09:45"), "test")   # high first
    s = d.stats()
    assert s["enough"] and s["days"] == 11
    assert s["high_time"]["median"] == "11:30 AM"
    assert s["low_first_share"] == round(10 / 11, 3)
    assert s["high_to_low_min"]["n"] == 1 and s["low_to_high_min"]["n"] == 10   # kept apart
    assert s["drift_low_min_per_day"] > 0
    assert fmt(13 * 60 + 5) == "1:05 PM"
