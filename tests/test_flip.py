"""Flip (trader request 2026-12-16): close the position, confirm flat, then enter the other side."""
from decimal import Decimal as Dec

from engine.models import Action, Side


def q(b, sym, bid, ask, n=1):
    for _ in range(n):
        b.set_quote(sym, bid, ask)


def long7(make_engine, **kw):
    e, b, r, c = make_engine(**kw)
    if not kw.get("auto", True):
        e.cfg["guard"]["confirm_s"] = 10**9      # broker positions lead undelivered fills in step mode
    b.shortable["ABC"] = 100_000
    q(b, "ABC", "3.68", "3.68")
    if not kw.get("auto", True):
        b.run()
    e.set_level("ABC", "3.40")
    e.enter("ABC", Side.LONG)
    if not kw.get("auto", True):
        b.run()
    e.set_target("ABC", price="99")
    return e, b, r, c


def test_flip_long_to_short(make_engine):
    e, b, r, c = long7(make_engine)
    q(b, "ABC", "3.80", "3.80")
    assert e.flip("ABC", "3.95") is None
    q(b, "ABC", "3.80", "3.80", 2)
    tr = e.trades["ABC"]
    assert tr.side is Side.SHORT and tr.risk_level == Dec("3.95")
    assert tr.held == 13                                   # $2 / (3.95 - 3.80) = 13
    assert b.positions()["ABC"].qty == -13
    assert b.max_qty_seen["ABC"] == 7                      # never more than the original long
    stops = e._l("ABC").stops()
    assert len(stops) == 1 and stops[0].spec.action is Action.BUY and stops[0].spec.qty == 13


def test_flip_level_on_wrong_side_is_refused(make_engine):
    e, b, *_ = long7(make_engine)
    q(b, "ABC", "3.80", "3.80")
    assert "above price" in e.flip("ABC", "3.70")
    assert e.trades["ABC"].side is Side.LONG and not e.trades["ABC"].exit_all


def test_flip_never_overlaps_exit_and_entry(make_engine):
    e, b, r, c = long7(make_engine, auto=False)
    q(b, "ABC", "3.80", "3.80")
    e.flip("ABC", "3.95")
    b.run()
    for _ in range(3):
        q(b, "ABC", "3.80", "3.80")
        b.run()
    assert b.min_qty_seen["ABC"] == -13 and b.max_qty_seen["ABC"] == 7
    pos = 0
    for f in b.fill_log:                                    # the short entry starts only once flat
        before = pos
        pos += f.qty if f.action is Action.BUY else -f.qty
        if pos < 0:
            assert before == 0 or before < 0
    assert e.trades["ABC"].side is Side.SHORT


def test_flip_entry_blocked_leaves_flat(make_engine):
    e, b, *_ = long7(make_engine)
    b.shortable["ABC"] = 0
    q(b, "ABC", "3.80", "3.80")
    e.flip("ABC", "3.95")
    q(b, "ABC", "3.80", "3.80", 2)
    assert "ABC" not in e.trades and b.positions().get("ABC") is None
    assert any("entry was blocked" in a.text for a in e.alerts)


def test_escape_cancels_the_flip_entry(make_engine):
    e, b, *_ = long7(make_engine, auto=False)
    q(b, "ABC", "3.80", "3.80")
    e.flip("ABC", "3.95")
    e.escape("ABC")
    b.run()
    for _ in range(3):
        q(b, "ABC", "3.80", "3.80")
        b.run()
    assert "ABC" not in e.trades and b.positions().get("ABC") is None


def test_flip_command_from_ui(make_engine):
    from engine.main import handle_command
    e, b, *_ = long7(make_engine)
    q(b, "ABC", "3.80", "3.80")
    assert handle_command(e, {"cmd": "flip", "symbol": "ABC"})["ok"] is False
    res = handle_command(e, {"cmd": "flip", "symbol": "ABC", "price": 3.95})
    assert res["ok"], res
    q(b, "ABC", "3.80", "3.80", 2)
    assert e.trades["ABC"].side is Side.SHORT
