"""SPEC §15 acceptance tests 1, 6, 8, 9, 11, 12, 17, 18, 20 and the §6.10 worked example,
run against the simulated broker."""
from decimal import Decimal as Dec

from engine.models import Action, EntryPreview, OrderSpec, OrderType, Rejection, Side
from tests.conftest import Clock, et_ts


def q(b, sym, bid, ask, n=1):
    for _ in range(n):
        b.set_quote(sym, bid, ask)


def long_7_at_368(make_engine, **kw):
    e, b, r, c = make_engine(**kw)
    q(b, "ABC", "3.68", "3.68")
    e.set_level("ABC", "3.40")
    p = e.enter("ABC", Side.LONG)
    if not kw.get("auto", True) is False:
        pass
    return e, b, r, c, p


# ---- 1 / 6: sizing ---------------------------------------------------------------
def test_01_sizing_zero_and_two_cent_spread(make_engine):
    e, b, *_ = make_engine()
    q(b, "ABC", "3.68", "3.68")
    e.set_level("ABC", "3.40")
    assert e.preview("ABC", Side.LONG).shares == 7
    q(b, "ABC", "3.66", "3.68")
    p = e.preview("ABC", Side.LONG)
    assert p.cap == Dec("3.72") and p.shares == 6


def test_06_under_minimum_stop_distance_rejected(make_engine):
    e, b, *_ = make_engine()
    q(b, "ABC", "3.68", "3.68")
    e.set_level("ABC", "3.66")
    p = e.preview("ABC", Side.LONG)
    assert isinstance(p, Rejection) and "minimum" in p.reason
    q(b, "ABC", "3.60", "3.68")                      # spread 0.08 -> minimum 0.16
    e.set_level("ABC", "3.55")
    assert isinstance(e.preview("ABC", Side.LONG), Rejection)


def test_wrong_side_level_and_no_level(make_engine):
    e, b, *_ = make_engine()
    q(b, "ABC", "3.68", "3.68")
    assert isinstance(e.preview("ABC", Side.LONG), Rejection)     # no level, not near LOD
    e.set_level("ABC", "3.90")
    r = e.preview("ABC", Side.LONG)
    assert isinstance(r, Rejection) and "short" in r.reason


def test_buying_power_and_borrow_checks(make_engine):
    e, b, *_ = make_engine()
    q(b, "ABC", "3.68", "3.68")
    e.set_level("ABC", "3.90")
    r = e.preview("ABC", Side.SHORT)
    assert isinstance(r, Rejection) and "borrow" in r.reason
    b.shortable["ABC"] = 5
    r = e.preview("ABC", Side.SHORT)
    assert isinstance(r, Rejection) and "shortable" in r.reason
    b.shortable["ABC"] = 10_000
    assert e.preview("ABC", Side.SHORT).shares == 9
    b.buying_power = Dec("10")
    assert isinstance(e.preview("ABC", Side.SHORT), Rejection)


# ---- 20: automatic stop near HOD -----------------------------------------------------
def _hod_500(e, b):
    b.print_trade("ABC", "5.00", 100, ts=et_ts(10, 0))
    b.shortable["ABC"] = 100_000


def test_20_short_near_hod(make_engine):
    e, b, *_ = make_engine()
    _hod_500(e, b)
    q(b, "ABC", "4.60", "4.60")
    p = e.preview("ABC", Side.SHORT)                         # no level: stop goes at HOD + cushion (2c min)
    assert p.risk_level == Dec("5.02") and p.auto_level and p.shares == 4
    e.set_level("ABC", "4.80")                               # tighter: kept
    p = e.preview("ABC", Side.SHORT)
    assert p.risk_level == Dec("4.80") and not p.auto_level
    e.set_level("ABC", "5.20")                               # wider: also kept (trader 2026-12-18: drag wins)
    assert e.preview("ABC", Side.SHORT).risk_level == Dec("5.20")


def test_20_not_near_hod_still_needs_level(make_engine):
    e, b, *_ = make_engine()
    _hod_500(e, b)
    q(b, "ABC", "4.40", "4.40")                              # 12% below
    assert isinstance(e.preview("ABC", Side.SHORT), Rejection)


# ---- entry, stop, default target (17) ------------------------------------------------
def test_entry_places_stop_and_5r_target(make_engine):
    e, b, r, c, p = long_7_at_368(make_engine)
    assert isinstance(p, EntryPreview)
    tr = e.trades["ABC"]
    assert tr.held == 7 and tr.avg == Dec("3.68") and tr.r == Dec("0.28")
    stops = e._l("ABC").stops()
    assert len(stops) == 1 and stops[0].spec.qty == 7 and stops[0].spec.stop == Dec("3.40")
    assert stops[0].spec.order_type is OrderType.STP_LMT and stops[0].spec.outside_rth
    assert tr.target_price == Dec("5.08") and tr.target_size == 1      # test 17, changed to 5R by the trader


def test_08_second_entry_key_does_nothing(make_engine):
    e, b, *_ = make_engine(auto=False)
    q(b, "ABC", "3.68", "3.68")
    b.run()
    e.set_level("ABC", "3.40")
    first = e.enter("ABC", Side.LONG)
    e.set_level("ABC", "3.40")
    second = e.enter("ABC", Side.LONG)                       # entry still pending at the broker
    assert isinstance(first, EntryPreview) and isinstance(second, Rejection)
    b.run()
    assert len([f for f in b.fill_log if f.action is Action.BUY]) == 1


def test_partial_fills_raise_stop_quantity(make_engine):
    e, b, *_ = make_engine()
    q(b, "ABC", "3.68", "3.68")
    b.max_fill_per_quote = 3
    e.set_level("ABC", "3.40")
    from engine.models import TIF
    e.cfg["entry"] = {"tif": "DAY"}                         # IOC fallback: DAY order filled over quotes
    e.enter("ABC", Side.LONG)
    q(b, "ABC", "3.68", "3.68", 2)
    led = e._l("ABC")
    assert e.trades["ABC"].held == 7
    assert sum(o.remaining for o in led.stops()) == 7
    assert b.max_qty_seen["ABC"] == 7


# ---- worked example §6.10 and test 4 through the engine ---------------------------
def test_worked_example_and_04(make_engine):
    e, b, r, c, _ = long_7_at_368(make_engine)
    e.set_target("ABC", price="9.99")                        # keep the default target out of the way
    q(b, "ABC", "3.98", "3.98")
    assert e.partial_exit("ABC", Dec("0.5")) == "exiting 4"
    q(b, "ABC", "3.98", "3.98", 2)                           # double bid/ask trigger needs 2 quotes
    tr = e.trades["ABC"]
    assert tr.held == 3
    stops = e._l("ABC").stops()
    assert len(stops) == 1 and stops[0].spec.qty == 3 and stops[0].spec.stop == Dec("3.40")
    assert e.move_stop("ABC", "4.24") is not None            # 2R while price is at 3.98: rejected
    q(b, "ABC", "3.40", "3.40", 2)                           # stopped on the remaining 3
    assert "ABC" not in e.trades
    assert e.journal[-1]["realized"] == "0.36"
    assert r.ticker_loss("ABC") == 0                         # test 4
    assert b.min_qty_seen["ABC"] >= 0


def test_stop_moves_tighten_only(make_engine):
    e, b, *_ = long_7_at_368(make_engine)[:2] + (None,)
    e.set_target("ABC", price="9.99")
    q(b, "ABC", "4.30", "4.30")
    assert e.stop_to("ABC", "BE") is None
    assert e._l("ABC").stops()[0].spec.stop == Dec("3.68")
    assert e.move_stop("ABC", "3.50").startswith("stops only tighten")   # below break-even: refused
    assert e.stop_to("ABC", "1R") is None
    assert e._l("ABC").stops()[0].spec.stop == Dec("3.96")


def test_stop_may_loosen_while_at_or_past_break_even(make_engine):
    e, b, *_ = long_7_at_368(make_engine)[:2] + (None,)
    e.set_target("ABC", price="9.99")
    q(b, "ABC", "4.40", "4.40")
    assert e.stop_to("ABC", "2R") is None                    # 4.24
    assert e.move_stop("ABC", "3.90") is None                # looser, still above avg 3.68
    assert e._l("ABC").stops()[0].spec.stop == Dec("3.90")
    assert e.move_stop("ABC", "3.68") is None                # exactly break-even is allowed
    assert e.move_stop("ABC", "3.67").startswith("stops only tighten")
    assert e._l("ABC").stops()[0].spec.stop == Dec("3.68")


def test_stop_below_break_even_stays_tighten_only(make_engine):
    e, b, *_ = long_7_at_368(make_engine)[:2] + (None,)
    e.set_target("ABC", price="9.99")
    q(b, "ABC", "3.80", "3.80")
    assert e.move_stop("ABC", "3.50") is None                # tighter than the 3.40 stop
    assert e.move_stop("ABC", "3.45").startswith("stops only tighten")


# ---- 9: race between a partial exit and a stop trigger --------------------------------
def test_09_partial_exit_racing_stop_never_goes_short(make_engine):
    e, b, *_ = make_engine(auto=False)
    q(b, "ABC", "3.68", "3.68")
    b.run()
    e.set_level("ABC", "3.40")
    e.enter("ABC", Side.LONG)
    b.run()
    e.set_target("ABC", price="9.99")
    assert e.trades["ABC"].held == 7
    # trader hits R at the same moment the market collapses through the stop
    e.partial_exit("ABC", Dec("0.5"))                       # modify request is queued, not processed
    q(b, "ABC", "3.38", "3.38", 2)                           # stop triggers and fills all 7 first
    b.run()                                                   # now the modify arrives: rejected (filled)
    q(b, "ABC", "3.30", "3.30", 3)
    b.run()
    assert b.positions().get("ABC") is None
    assert b.min_qty_seen["ABC"] == 0
    assert not [o for o in b.open_orders() if o.spec.symbol == "ABC"]


def test_09b_modify_lands_then_stop_and_exit_fill_together(make_engine):
    e, b, *_ = make_engine(auto=False)
    q(b, "ABC", "3.68", "3.68")
    b.run()
    e.set_level("ABC", "3.40")
    e.enter("ABC", Side.LONG)
    b.run()
    e.set_target("ABC", price="9.99")
    e.partial_exit("ABC", Dec("0.5"))
    b.process()                                              # broker applies modify (qty 4, executable)
    q(b, "ABC", "3.38", "3.38", 2)                           # exit fills 4 before the engine hears of it
    b.run()                                                   # engine now places the 3-share stop
    q(b, "ABC", "3.30", "3.30", 3)
    b.run()
    assert b.min_qty_seen["ABC"] == 0
    assert b.positions().get("ABC") is None


def test_full_exit_by_modification(make_engine):
    e, b, r, c, _ = long_7_at_368(make_engine)
    q(b, "ABC", "3.60", "3.61")
    e.full_exit("ABC")
    q(b, "ABC", "3.60", "3.61", 2)
    assert "ABC" not in e.trades and b.positions().get("ABC") is None
    assert len([o for o in b.orders.values()]) == 2          # entry + the stop that became the exit


def test_escalation_reprices_unfilled_exit(make_engine):
    e, b, r, c, _ = long_7_at_368(make_engine)
    q(b, "ABC", "3.60", "3.61")
    e.full_exit("ABC")
    q(b, "ABC", "3.55", "3.56")                              # market runs away before the trigger
    q(b, "ABC", "3.50", "3.51")
    q(b, "ABC", "3.50", "3.51")
    assert "ABC" not in e.trades
    sells = [f for f in b.fill_log if f.action is Action.SELL]
    assert sum(f.qty for f in sells) == 7
    assert sells[0].price < Dec("3.60")                     # limit was walked down to the bid


def test_exit_method_b(make_engine, cfg):
    cfg["stops"]["exit_method"] = "B"
    e, b, r, c, _ = long_7_at_368(make_engine)
    q(b, "ABC", "3.60", "3.61")
    e.full_exit("ABC")
    assert "ABC" not in e.trades


# ---- 12: kill rule -------------------------------------------------------------------
def test_12_kill_fires_at_5_dollars(make_engine):
    e, b, *_ = make_engine()
    q(b, "ABC", "3.68", "3.68")
    e.set_level("ABC", "3.40")
    e.enter("ABC", Side.LONG, big=True)                      # $4 risk -> 14 shares
    tr = e.trades["ABC"]
    assert tr.held == 14
    # gap through the stop without trading it: bid jumps from 3.68 to 3.32 -> -$5.04 unrealized
    b.trigger_count = 99
    q(b, "ABC", "3.33", "3.34")                              # -4.90: no kill
    assert not tr.kill_fired
    q(b, "ABC", "3.32", "3.33")                              # -5.04: kill
    assert tr.kill_fired and tr.exit_all
    b.trigger_count = 2
    q(b, "ABC", "3.32", "3.33", 2)
    assert "ABC" not in e.trades
    assert any("KILL" in a.text for a in e.alerts)


# ---- 18: panic on one ticker ---------------------------------------------------------
def test_18_ctrl_x_only_touches_focused_ticker(make_engine):
    e, b, *_ = make_engine()
    for s in ("AAA", "BBB"):
        q(b, s, "3.68", "3.68")
        e.set_level(s, "3.40")
        e.enter(s, Side.LONG)
    e.panic("AAA")
    q(b, "AAA", "3.68", "3.68", 2)
    assert "AAA" not in e.trades and b.positions().get("AAA") is None
    assert e.trades["BBB"].held == 7 and len(e._l("BBB").stops()) == 1


# ---- 11: app killed mid-trade -------------------------------------------------------
def test_11_restart_reconciles(make_engine):
    e, b, r, c, _ = long_7_at_368(make_engine)
    stop_id = e._l("ABC").stops()[0].order_id
    del e                                                    # app dies; the broker keeps the stop
    assert any(o.order_id == stop_id for o in b.open_orders())
    e2, _, r2, _ = make_engine(broker=b, clock=c)            # same broker, same databases
    tr = e2.trades["ABC"]
    assert tr.held == 7 and tr.risk_level == Dec("3.40") and tr.r == Dec("0.28")
    assert [o.order_id for o in e2._l("ABC").stops()] == [stop_id]   # adopted, not duplicated
    q(b, "ABC", "3.40", "3.40", 2)
    assert "ABC" not in e2.trades and b.min_qty_seen["ABC"] == 0
    assert r2.ticker_loss("ABC") == Dec("1.96")


def test_disconnect_blocks_entries_until_reconciled(make_engine):
    e, b, *_ = make_engine()
    q(b, "ABC", "3.68", "3.68")
    b.disconnect()
    e.set_level("ABC", "3.40")
    assert isinstance(e.enter("ABC", Side.LONG), Rejection)
    b.reconnect()
    assert isinstance(e.enter("ABC", Side.LONG), EntryPreview)


# ---- Position Guard -----------------------------------------------------------------
def test_guard_flattens_outside_oversize(make_engine):
    e, b, r, c, _ = long_7_at_368(make_engine)
    b.outside_trade("ABC", Action.BUY, 10, "3.70")           # bought 10 more in TWS
    e.tick()
    q(b, "ABC", "3.60", "3.60", 2)
    assert b.positions().get("ABC") is None
    assert b.min_qty_seen["ABC"] == 0
    assert any("position guard" in a.text for a in e.alerts)
    assert r.ticker_loss("ABC") > 0


def test_guard_smaller_reduces_coverage_and_blocks(make_engine):
    e, b, r, c, _ = long_7_at_368(make_engine)
    b.outside_trade("ABC", Action.SELL, 3, "3.70")           # sold 3 in TWS
    e.tick()
    assert e.trades["ABC"].held == 4
    assert sum(o.remaining for o in e._l("ABC").stops()) == 4
    assert e._u("ABC").guard_block
    q(b, "ABC", "3.40", "3.40", 2)
    assert b.min_qty_seen["ABC"] == 0


def test_guard_unknown_order_blocks_entries(make_engine):
    e, b, *_ = make_engine()
    q(b, "ABC", "3.68", "3.68")
    b.outside_order("ABC", OrderSpec("ABC", Action.BUY, 5, OrderType.LMT, Dec("3.00"), ref="tws"))
    e.tick()
    e.set_level("ABC", "3.40")
    assert isinstance(e.enter("ABC", Side.LONG), Rejection)


def test_overnight_entry_refused_when_not_eligible(make_engine):
    e, b, *_ = make_engine(clock=Clock(et_ts(21, 0)))
    q(b, "ABC", "3.68", "3.68")
    e.set_level("ABC", "3.40")
    assert isinstance(e.enter("ABC", Side.LONG), Rejection)
    b.overnight_ok.add("ABC")
    assert isinstance(e.enter("ABC", Side.LONG), EntryPreview)


def test_marked_target_goes_to_the_journal(make_engine):
    e, b, *_ = long_7_at_368(make_engine)[:2] + (None,)
    e.set_target("ABC", r_mult="2.5")                        # 3.68 + 2.5 x 0.28 = 4.38
    q(b, "ABC", "3.40", "3.40", 2)                           # stopped out
    row = e.journal[-1]
    assert row["marked_price"] == "4.3800" and Dec(row["marked_r"]) == Dec("2.5")
