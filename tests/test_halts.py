"""LULD halt bands and the entry rule confirmed by the trader on 2026-12-16."""
from decimal import Decimal as Dec

import pytest

from engine.halts import LuldTracker
from engine.models import EntryPreview, Rejection, Side
from engine.sessions import ET, SessionClock
from tests.conftest import Clock, et_ts


def bands_at(cfg, prev_close, trades, at, tier1=False):
    t = LuldTracker("ABC", cfg, tier1=tier1)
    t.set_prev_close(Dec(prev_close))
    for ts, px in trades:
        t.on_trade(ts, SessionClock.to_et(ts), Dec(px))
    return t.bands(SessionClock.to_et(at))


@pytest.mark.parametrize("pc,ref,lo,hi,label", [
    ("3.20", "5.00", "4.50", "5.50", "10%"),      # closed above $3: tight 10% band
    ("2.80", "5.00", "4.00", "6.00", "20%"),      # closed at/below $3: 20% even when trading at $5
    ("0.50", "0.60", "0.45", "0.75", "$0.15"),    # under $0.75: lesser of $0.15 or 75%
    ("0.10", "0.12", "0.03", "0.21", "$0.09"),    # 75% of 0.12 = 0.09 < 0.15
])
def test_regular_bands_by_prior_close(cfg, pc, ref, lo, hi, label):
    start = et_ts(10, 0)
    trades = [(start + i, ref) for i in range(300)]
    b = bands_at(cfg, pc, trades, start + 299)
    assert (b.lower, b.upper, b.pct_label) == (Dec(lo), Dec(hi), label)


def test_tier1_is_5_percent(cfg):
    start = et_ts(10, 0)
    b = bands_at(cfg, "10", [(start, "10")], start, tier1=True)
    assert (b.lower, b.upper) == (Dec("9.50"), Dec("10.50"))


def test_doubling_after_1535_except_tier2_above_3(cfg):
    t0 = et_ts(15, 36)
    assert bands_at(cfg, "3.20", [(t0, "5")], t0).pct_label == "10%"
    b = bands_at(cfg, "2.80", [(t0, "2.80")], t0)
    assert b.pct_label == "20% x2" and b.lower == Dec("1.68")
    assert bands_at(cfg, "10", [(t0, "10")], t0, tier1=True).pct_label == "5% x2"


def test_reference_is_5_minute_mean_and_moves_on_1_percent(cfg):
    t = LuldTracker("ABC", cfg)
    t.set_prev_close(Dec("4.00"))
    s = et_ts(10, 0)
    t.on_trade(s, SessionClock.to_et(s), Dec("4.00"))
    assert t.ref == Dec("4.00")
    t.on_trade(s + 1, SessionClock.to_et(s + 1), Dec("4.06"))     # mean 4.03: < 1% away, no move
    assert t.ref == Dec("4.00")
    t.on_trade(s + 2, SessionClock.to_et(s + 2), Dec("4.14"))     # mean 4.0667: >= 1%, but < 30 s old
    assert t.ref == Dec("4.00")
    t.on_trade(s + 31, SessionClock.to_et(s + 31), Dec("4.12"))   # 30 s later: mean 4.08 moves it
    assert t.ref == (Dec("4.00") + Dec("4.06") + Dec("4.14") + Dec("4.12")) / 4
    later = s + 400                                                # earlier prints fall out of the window
    t.on_trade(later, SessionClock.to_et(later), Dec("5.00"))
    assert t.ref == Dec("5.00")


def test_no_bands_premarket_or_after_hours(cfg):
    assert bands_at(cfg, "3.20", [], et_ts(8, 0)) is None
    assert bands_at(cfg, "3.20", [], et_ts(17, 0)) is None


def test_overnight_bands(cfg):
    trades = [(et_ts(15, 59), "5.00"), (et_ts(19, 0), "5.50")]
    b = bands_at(cfg, "4.00", trades, et_ts(21, 30))
    assert b.kind == "overnight"
    assert b.lower == Dec("2.00") and b.upper == Dec("8.50")        # $3 minimum beats 20%


# ---- entry rule ----------------------------------------------------------------
def _engine_with_band(make_engine, prev_close="3.20"):
    e, b, r, c = make_engine(clock=Clock(et_ts(10, 0)))
    e._m("ABC").set_prev_close(Dec(prev_close))
    b.print_trade("ABC", "4.00", 100, ts=et_ts(9, 31))             # LOD far below, so 5.1a doesn't apply
    b.print_trade("ABC", "6.00", 100, ts=et_ts(9, 32))             # HOD far above, likewise
    for i in range(30):
        b.print_trade("ABC", "5.00", 100, ts=et_ts(10, 0) - 30 + i)
    b.set_quote("ABC", "5.00", "5.00")
    b.shortable["ABC"] = 100_000
    return e, b, r, c


def test_long_stop_beyond_lower_band_warns_but_is_allowed(make_engine):
    e, b, *_ = _engine_with_band(make_engine)                      # band 4.50 - 5.50
    e.set_level("ABC", "4.40")
    p = e.enter("ABC", Side.LONG)
    assert isinstance(p, EntryPreview) and any(w.startswith("HALT RISK") for w in p.warnings)
    assert any("HALT RISK" in a.text and a.level == "warn" for a in e.alerts)


def test_stop_inside_band_has_no_halt_risk_warning(make_engine):
    e, b, *_ = _engine_with_band(make_engine)
    e.set_level("ABC", "4.60")
    p = e.enter("ABC", Side.LONG)
    assert isinstance(p, EntryPreview) and not any(w.startswith("HALT RISK") for w in p.warnings)
    assert any("halt band" in w for w in p.warnings)


def test_short_stop_beyond_upper_band_warns_but_is_allowed(make_engine):
    e, b, *_ = _engine_with_band(make_engine)
    e.set_level("ABC", "5.60")
    p = e.enter("ABC", Side.SHORT)
    assert isinstance(p, EntryPreview) and any(w.startswith("HALT RISK") for w in p.warnings)


def test_wider_band_allows_the_same_stop(make_engine):
    e, b, *_ = _engine_with_band(make_engine, prev_close="2.80")   # 20%: band 4.00 - 6.00
    e.set_level("ABC", "4.40")
    assert isinstance(e.enter("ABC", Side.LONG), EntryPreview)


def test_band_moving_inside_stop_warns_once(make_engine):
    e, b, r, c = _engine_with_band(make_engine)
    e.set_level("ABC", "4.60")
    e.enter("ABC", Side.LONG)
    e.set_target("ABC", price="99")
    stop = e.trades["ABC"].stop_price
    t = et_ts(10, 0)
    for i in range(400):                                           # stock runs; reference follows
        t += 1
        c.t = t
        b.print_trade("ABC", "5.40", 100, ts=t)
    b.set_quote("ABC", "5.40", "5.40")
    b.set_quote("ABC", "5.40", "5.40")
    warns = [a for a in e.alerts if "inside your stop" in a.text]
    assert len(warns) == 1 and e.trades["ABC"].stop_price == stop  # warned, stop not moved
