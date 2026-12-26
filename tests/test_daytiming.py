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


def test_swings_and_drop_after_the_high():
    from engine.daytiming import swings
    t = lambda i: 1_800_000_000 + 60 * i  # noqa: E731
    path = [5.0, 5.1, 5.4, 5.6, 5.5, 5.2, 5.0, 5.3, 5.8, 6.0, 5.9, 5.4, 5.1]
    bars = [(t(i), p, p, p, p) for i, p in enumerate(path)]
    sw = swings(bars, 0.05)
    assert [s_[0] for s_ in sw] == [1, -1, 1, -1]
    assert sw[0][2] == 5.0 and sw[0][4] == 5.6 and sw[1][4] == 5.0 and sw[2][4] == 6.0
    assert sw[2][1] == t(6) and sw[2][3] == t(9)
    day = dt.date(2026, 12, 21)
    tm = timing(day_bars(day, "15:00", "10:30"))
    assert tm["low_after_hod"] == 4.0 and tm["low_after_hod_t"] > tm["hod_t"]


def test_swing_setting_is_remembered_and_recalculates(tmp_path):
    d = DayTiming(tmp_path / "t.sqlite")
    day = dt.date(2026, 12, 21)
    bars = day_bars(day, "10:00", "11:30")
    d.add(day.isoformat(), "AAA", bars, "test")
    n5 = d.stats()["swings"]["count"]
    assert d.set_swing_pct(0.40) == 1
    assert d.stats()["swings"]["count"] < n5 and d.stats()["swings"]["min_pct"] == 0.40
    assert DayTiming(tmp_path / "t.sqlite").swing_pct == 0.40      # remembered
