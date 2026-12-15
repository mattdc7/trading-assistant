"""Adding to an open position (M, 2026-12-14): allowed only while the position is smaller than the trade's
risk amount allows at its current stop. Total loss if the stop is hit stays within that amount."""
from decimal import Decimal as Dec

from engine.models import EntryPreview, Rejection, Side
from tests.conftest import et_ts


def q(b, sym, bid, ask, n=1):
    for _ in range(n):
        b.set_quote(sym, bid, ask)


def long7(make_engine):
    e, b, r, c = make_engine()
    q(b, "ABC", "3.68", "3.68")
    e.set_level("ABC", "3.40")
    e.enter("ABC", Side.LONG)
    e.set_target("ABC", price="9.99")
    return e, b, r, c


def stop_qty(e):
    return sum(o.remaining for o in e._l("ABC").stops())


def test_full_size_position_cannot_add(make_engine):
    e, b, *_ = long7(make_engine)                           # 7 x 0.28 = $1.96 of the $2.00 used
    r = e.enter("ABC", Side.LONG)
    assert isinstance(r, Rejection) and "1 share" in r.reason
    assert e.trades["ABC"].held == 7


def test_add_after_partial_fills_up_to_trade_risk(make_engine):
    e, b, risk, c = long7(make_engine)
    q(b, "ABC", "3.98", "3.98")
    e.partial_exit("ABC", Dec("0.5"))
    q(b, "ABC", "3.98", "3.98", 2)
    assert e.trades["ABC"].held == 3                        # 3 x 0.28 = $0.84 used, $1.16 left
    p = e.enter("ABC", Side.LONG)                           # 1.16 / (3.98 - 3.40) = 2 shares
    assert isinstance(p, EntryPreview) and p.shares == 2 and p.risk_level == Dec("3.40")
    tr = e.trades["ABC"]
    assert tr.held == 5 and stop_qty(e) == 5
    assert tr.avg == (3 * Dec("3.68") + 2 * Dec("3.98")) / 5
    assert tr.r == Dec("0.28")                              # R stays locked from the original entry
    assert tr.held * (tr.avg - tr.stop_price) <= Dec("2.00")
    q(b, "ABC", "3.40", "3.40", 2)
    assert "ABC" not in e.trades and b.min_qty_seen["ABC"] == 0


def test_stop_at_break_even_frees_the_full_risk(make_engine):
    e, b, *_ = long7(make_engine)
    q(b, "ABC", "4.30", "4.30")
    assert e.stop_to("ABC", "BE") is None                   # stop 3.68: shares held risk $0
    p = e.enter("ABC", Side.LONG)                           # $2 / (4.30 - 3.68) = 3 shares
    assert p.shares == 3
    assert e.trades["ABC"].held == 10 and stop_qty(e) == 10
    assert e._l("ABC").stops()[0].spec.stop == Dec("3.68")


def test_add_uses_the_trades_own_risk_amount(make_engine):
    e, b, *_ = make_engine()
    q(b, "ABC", "3.68", "3.68")
    e.set_level("ABC", "3.40")
    e.enter("ABC", Side.LONG, big=True)                      # big: $4 -> 14 shares, $3.92 used
    assert e.trades["ABC"].held == 14
    assert isinstance(e.enter("ABC", Side.LONG, big=False), Rejection)


def test_opposite_side_while_open_is_rejected(make_engine):
    e, b, *_ = long7(make_engine)
    b.shortable["ABC"] = 10_000
    r = e.enter("ABC", Side.SHORT)
    assert isinstance(r, Rejection) and "close it" in r.reason


def test_add_respects_ticker_budget(make_engine):
    e, b, risk, c = make_engine()
    risk.record_closed_trade("ABC", Dec("-8.50"), e.today())   # $1.50 left on ABC
    q(b, "ABC", "4.30", "4.30")
    e.set_level("ABC", "4.00")
    e.enter("ABC", Side.LONG)                               # $1.50 budget / 0.30 = 5 shares, open risk $1.50
    e.set_target("ABC", price="9.99")
    assert e.trades["ABC"].held == 5
    q(b, "ABC", "4.70", "4.70")
    e.stop_to("ABC", "BE")                                  # open risk 0 -> $1.50 of ticker budget back
    p = e.enter("ABC", Side.LONG)                           # trade room $2, ticker room $1.50 -> 1.50/0.40 = 3
    assert p.shares == 3 and "size reduced" in p.warnings
