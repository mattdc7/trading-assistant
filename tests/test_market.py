"""SPEC §15 test 19 (VWAP restarts) and §2 session highs/lows and reference levels."""
from decimal import Decimal as Dec

from engine.market.state import TickerState
from engine.sessions import Session, SessionClock
from tests.conftest import et_ts


def test_19_vwap_restarts_each_session(cfg):
    m = TickerState("ABC", SessionClock(cfg))
    m.on_trade(et_ts(3, 59), "9", 100)                     # overnight from 20:00 the previous day
    anchors = []
    for (h, mi), px in [((4, 0), "2"), ((4, 30), "4"), ((9, 30), "10"), ((15, 59), "12"),
                        ((16, 0), "20"), ((19, 59), "22"), ((20, 0), "30")]:
        m.on_trade(et_ts(h, mi), px, 100)
        anchors.append(m.vwap_segments[-1].anchor.strftime("%H:%M"))
        if (h, mi) in ((4, 0), (9, 30), (16, 0), (20, 0)):
            assert m.vwap == Dec(px)                         # fresh segment: VWAP equals the first print
    assert anchors == ["04:00", "04:00", "09:30", "09:30", "16:00", "16:00", "20:00"]
    assert len(m.vwap_segments) == 5                         # earlier segments kept for drawing
    assert m.vwap_segments[1].value == Dec("3")


def test_session_levels_kept_separate(cfg):
    m = TickerState("ABC", SessionClock(cfg))
    m.on_trade(et_ts(5, 0), "6.00", 100)
    m.on_trade(et_ts(6, 0), "5.00", 100)
    assert m.session is Session.PRE and m.reference_high == Dec("6.00") and m.reference_low == Dec("5.00")
    m.on_trade(et_ts(9, 31), "5.50", 100)
    m.on_trade(et_ts(10, 0), "5.80", 100)
    assert (m.pm_high, m.hod, m.lod) == (Dec("6.00"), Dec("5.80"), Dec("5.50"))
    assert m.reference_high == Dec("5.80")                   # HOD from 9:30
    m.on_trade(et_ts(16, 30), "7.00", 100)
    assert m.ah_high == Dec("7.00") and m.reference_high == Dec("5.80")   # AH keeps the regular HOD
    # % lines follow the current session's high (trader 2026-12-20): the AH high after 16:00
    levels = dict((float(t), p) for t, p in m.reversion_levels([0.1, 0.5]))
    assert levels[0.1] == Dec("6.300") and levels[0.5] == Dec("3.500")
    assert m.session_high == (Dec("7.00"), "AH high")


def test_bars(cfg):
    m = TickerState("ABC", SessionClock(cfg))
    t0 = et_ts(10, 0)
    for i, px in enumerate(["1", "3", "2", "4"]):
        m.on_trade(t0 + i * 2, px, 10)                       # 0,2,4 -> first 5s bar; 6 -> next
    b = m.bars_5s.last_completed
    assert (b.o, b.h, b.l, b.c, b.v) == (Dec(1), Dec(3), Dec(1), Dec(2), 30)
    assert m.bars_1m.current.h == Dec(4)
