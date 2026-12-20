"""Phase 3 (SPEC §15): failed-HOD test, parabolic candle, weakness, front-side gate, tick-by-tick slots,
conditional entries (acceptance tests 7, 15, 16)."""
from decimal import Decimal as Dec

import pytest

from tests.conftest import Clock, et_ts
from engine.config import load_config
from engine.main import handle_command
from engine.models import EntryPreview, Rejection, Side
from engine.slots import SlotManager, assign


@pytest.fixture
def gate_cfg():
    return load_config(overrides={"guard": {"confirm_checks": 1, "confirm_s": 0},
                                  "gates": {"front_side_short": "block"}})


@pytest.fixture
def gated(gate_cfg, tmp_path):
    from engine.app import Engine, EngineStore
    from engine.broker.sim import SimBroker
    from engine.risk.core import RiskEngine, RiskStore
    from engine.risk.service import LocalRiskClient

    def _make(clock=None):
        clock = clock or Clock(et_ts(10, 0))
        b = SimBroker(gate_cfg, auto=True, net_liq="2000")
        b.shortable["ABC"] = 1_000_000
        e = Engine(gate_cfg, b, LocalRiskClient(RiskEngine(gate_cfg, RiskStore(tmp_path / "r.sqlite"))),
                   EngineStore(tmp_path / "e.sqlite"), now=clock)
        e.start_day()
        e.reconcile()
        return e, b, clock
    return _make


def at(c, b, sec, price, side="buy", size=100, h=10, m=0):
    """Print one trade `sec` seconds after h:m, with the quote set so it classifies as `side`."""
    t = et_ts(h, m) + sec
    c.t = t
    p = Dec(str(price))
    if side == "buy":
        b.set_quote("ABC", p - Dec("0.01"), p, ts=t)
    else:
        b.set_quote("ABC", p, p + Dec("0.01"), ts=t)
    b.print_trade("ABC", p, size, ts=t)


def flat_then_spike(c, b):
    for s in range(0, 180, 10):                   # 10:00-10:03 flat at 4.00: completed 1-min candles
        at(c, b, s, "4.00")
    for s, p in ((180, "4.20"), (185, "4.50"), (190, "4.80"), (195, "5.00")):   # +25% in the 10:03 candle
        at(c, b, s, p)


def weakness(c, b):
    """After the 5.00 high: 22 trades at the bid over 20 s, 5-sec highs 4.95, 4.92 ... below 5.00."""
    prices = ["4.95"] * 5 + ["4.92"] * 5 + ["4.90"] * 12
    for i, p in enumerate(prices):
        at(c, b, 200 + i, p, side="sell")


# ---- signals ------------------------------------------------------------------------------
def test_parabolic_and_weakness_detected(gated):
    e, b, c = gated()
    flat_then_spike(c, b)
    m = e._m("ABC")
    assert "from the previous 1-min close" in (m.parabolic() or "")
    assert not m.micro.weak.confirmed
    weakness(c, b)
    assert m.micro.weak.confirmed
    assert m.micro.weak.sell_share > 0.9


def test_new_high_resets_weakness(gated):
    e, b, c = gated()
    flat_then_spike(c, b)
    weakness(c, b)
    assert e._m("ABC").micro.weak.confirmed
    at(c, b, 225, "5.01")                           # new HOD: the window starts over
    assert not e._m("ABC").micro.weak.confirmed


def failed_test_sequence(c, b):
    flat_then_spike(c, b)                           # HOD 5.00 at 10:03:15
    for s in range(200, 300, 10):                   # pull back 4%, the 10:04 candle completes below 5.00
        at(c, b, s, "4.80", side="sell")
    at(c, b, 300, "4.85")                           # 10:05 -> 10:04 candle completed
    at(c, b, 310, "4.96")                           # back within 1% of the high: retest
    at(c, b, 312, "4.97")                           # retest high 4.97
    at(c, b, 316, "4.95", side="sell")              # next 5-sec bar: lower high
    at(c, b, 320, "4.92", side="sell")              # >= 1% below 4.97 -> failed


def test_failed_hod_test_makes_back_side(gated):
    e, b, c = gated()
    failed_test_sequence(c, b)
    m = e._m("ABC")
    assert m.micro.test.state == "failed"
    assert m.micro.back_side
    assert any("failed HOD test" in a.text for a in e.alerts)
    at(c, b, 330, "5.02")                           # a new high: front side again
    assert not m.micro.back_side


def test_no_failure_without_the_pullback_candle(gated):
    e, b, c = gated()
    flat_then_spike(c, b)
    at(c, b, 200, "4.80", side="sell")              # 4% pullback, but no completed 1-min candle below yet
    at(c, b, 205, "4.97")                           # back near the high inside the same minute
    at(c, b, 212, "4.95", side="sell")
    at(c, b, 216, "4.90", side="sell")
    assert e._m("ABC").micro.test.state == "wait_pullback"


# ---- front-side gate (acceptance test 7) ------------------------------------------------------
def test_front_side_short_blocked_without_parabolic_and_weakness(gated):
    e, b, c = gated()
    flat_then_spike(c, b)
    e.set_level("ABC", "5.05")
    r = e.enter("ABC", Side.SHORT)
    assert isinstance(r, Rejection) and "front-side" in r.reason and "weakness" in r.reason


def test_front_side_short_allowed_with_all_three(gated):
    e, b, c = gated()
    flat_then_spike(c, b)
    weakness(c, b)
    e.set_level("ABC", "5.05")
    r = e.enter("ABC", Side.SHORT)
    assert isinstance(r, EntryPreview), r
    assert any("FRONT-SIDE short allowed" in w for w in r.warnings)
    assert e.trades["ABC"].setup == "front-side short"


def test_front_side_short_needs_level_at_the_high(gated):
    e, b, c = gated()
    flat_then_spike(c, b)
    weakness(c, b)
    e.set_level("ABC", "4.99")
    r = e.enter("ABC", Side.SHORT)
    assert isinstance(r, Rejection) and "at or above the reference high" in r.reason


def test_front_side_short_blocked_without_a_tick_by_tick_slot(gated):
    e, b, c = gated()
    b.no_tbt = {"ABC"}
    flat_then_spike(c, b)
    weakness(c, b)
    e.set_level("ABC", "5.05")
    r = e.enter("ABC", Side.SHORT)
    assert isinstance(r, Rejection) and "tick-by-tick" in r.reason


def test_back_side_short_allowed(gated):
    e, b, c = gated()
    failed_test_sequence(c, b)
    e.set_level("ABC", "5.01")
    r = e.enter("ABC", Side.SHORT)
    assert isinstance(r, EntryPreview), r
    assert e.trades["ABC"].setup == "back-side short"


def test_longs_never_gated(gated):
    e, b, c = gated()
    flat_then_spike(c, b)
    e.set_level("ABC", "4.70")
    assert isinstance(e.enter("ABC", Side.LONG), EntryPreview)


def test_gate_can_be_a_warning(gate_cfg, tmp_path):
    from engine.app import Engine, EngineStore
    from engine.broker.sim import SimBroker
    from engine.risk.core import RiskEngine, RiskStore
    from engine.risk.service import LocalRiskClient
    cfg = gate_cfg.with_overrides({"gates": {"front_side_short": "warn"}})
    c = Clock(et_ts(10, 0))
    b = SimBroker(cfg, auto=True, net_liq="2000")
    b.shortable["ABC"] = 10_000
    e = Engine(cfg, b, LocalRiskClient(RiskEngine(cfg, RiskStore(tmp_path / "r.sqlite"))), EngineStore(":memory:"), now=c)
    e.start_day(); e.reconcile()
    flat_then_spike(c, b)
    e.set_level("ABC", "5.05")
    r = e.enter("ABC", Side.SHORT)
    assert isinstance(r, EntryPreview) and any(w.startswith("WARNING front-side") for w in r.warnings)


# ---- slots ------------------------------------------------------------------------------------
def test_slot_priority_positions_then_focused_then_others():
    assert assign(3, ["P1"], ["F1", "P1"], ["O1", "O2"]) == ["P1", "F1", "O1"]
    assert assign(1, [], ["F1"], ["O1"]) == ["F1"]

    class B:
        got = None

        def set_tick_by_tick(self, s):
            B.got = list(s)
    sm = SlotManager(B(), 2)
    assert sm.update(["A"], ["B"], ["C"]) == (["A", "B"], [])
    assert B.got == ["A", "B"]
    assert sm.update([], ["B"], ["C"]) == (["C"], ["A"])


# ---- conditional entries (acceptance tests 15, 16) -----------------------------------------
def test_conditional_fires_once_and_expires_with_its_position(make_engine):
    c = Clock(et_ts(10, 0))
    e, b, *_ = make_engine(clock=c)
    b.set_quote("ABC", "5.00", "5.01")
    b.print_trade("ABC", "5.00", 100, ts=c())
    e.set_level("ABC", "4.80")
    cond = e.arm("ABC", Side.LONG, "5.10")
    assert cond.direction == 1 and cond.level == Dec("4.80")
    assert e._u("ABC").trader_level is None
    b.set_quote("ABC", "5.05", "5.06")
    b.print_trade("ABC", "5.05", 100, ts=c())
    assert "ABC" not in e.trades
    b.set_quote("ABC", "5.11", "5.12")
    b.print_trade("ABC", "5.11", 100, ts=c())           # trades through 5.10 -> fires
    tr = e.trades["ABC"]
    assert cond.state == "fired" and tr.held > 0 and "conditional" in tr.setup
    held = tr.held
    b.set_quote("ABC", "5.20", "5.21")
    b.print_trade("ABC", "5.20", 100, ts=c())           # one-shot: no second entry
    assert e.trades["ABC"].held == held
    e.full_exit("ABC")
    b.set_quote("ABC", "5.20", "5.21")
    assert "ABC" not in e.trades
    assert cond.state == "expired"
    b.print_trade("ABC", "5.30", 100, ts=c())
    assert "ABC" not in e.trades                        # expired: never fires again


def test_conditional_short_fires_below_the_trigger(make_engine):
    c = Clock(et_ts(10, 0))
    e, b, *_ = make_engine(clock=c)
    b.shortable["ABC"] = 10_000
    b.set_quote("ABC", "5.00", "5.01")
    b.print_trade("ABC", "5.00", 100, ts=c())
    e.set_level("ABC", "5.20")
    cond = e.arm("ABC", Side.SHORT, "4.90")
    assert cond.direction == -1
    b.set_quote("ABC", "4.89", "4.90")
    b.print_trade("ABC", "4.89", 100, ts=c())
    assert cond.state == "fired" and e.trades["ABC"].side is Side.SHORT


def test_conditionals_cancelled_at_2000_and_never_fire_overnight(make_engine):
    c = Clock(et_ts(19, 59))
    e, b, *_ = make_engine(clock=c)
    b.set_quote("ABC", "5.00", "5.01")
    b.print_trade("ABC", "5.00", 100, ts=c())
    e.set_level("ABC", "4.80")
    cond = e.arm("ABC", Side.LONG, "5.10")
    c.t = et_ts(20, 0, 5)
    b.set_quote("ABC", "5.11", "5.12")
    b.print_trade("ABC", "5.11", 100, ts=c())           # overnight: never fires
    assert "ABC" not in e.trades
    e.tick()
    assert cond.state == "cancelled"
    e.set_level("ABC", "4.80")
    r = e.arm("ABC", Side.LONG, "5.30")
    assert isinstance(r, Rejection) and "20:00" in r.reason


def test_escape_disarms(make_engine):
    e, b, *_ = make_engine()
    b.set_quote("ABC", "5.00", "5.01")
    b.print_trade("ABC", "5.00", 100)
    cond = e.arm("ABC", Side.LONG, "5.10")
    assert e.snapshot("ABC")["conditionals"][0]["trigger"] == 5.10
    e.escape("ABC")
    assert cond.state == "cancelled"
    assert e.snapshot("ABC")["conditionals"] == []


def test_arm_rejects_a_level_on_the_wrong_side(make_engine):
    e, b, *_ = make_engine()
    b.set_quote("ABC", "5.00", "5.01")
    b.print_trade("ABC", "5.00", 100)
    e.set_level("ABC", "5.20")
    assert isinstance(e.arm("ABC", Side.LONG, "5.10"), Rejection)


def test_arm_command(make_engine):
    e, b, *_ = make_engine()
    b.set_quote("ABC", "5.00", "5.01")
    b.print_trade("ABC", "5.00", 100)
    r = handle_command(e, {"cmd": "arm", "symbol": "ABC", "side": "long", "trigger": 5.1})
    assert r["ok"], r
    r = handle_command(e, {"cmd": "disarm", "symbol": "ABC"})
    assert r["ok"]


# ---- journal ---------------------------------------------------------------------------------
def test_journal_row_has_setup_slippage_and_outcome(make_engine):
    e, b, *_ = make_engine()
    b.set_quote("ABC", "5.00", "5.01")
    e.set_level("ABC", "4.80")
    e.enter("ABC", Side.LONG)
    tr = e.trades["ABC"]
    e.move_stop("ABC", "4.85")
    b.set_quote("ABC", "5.30", "5.31")
    e.full_exit("ABC")
    b.set_quote("ABC", "5.30", "5.31")
    row = e.store.journal_rows()[-1]
    assert row["setup"] == "long" and row["outcome"] == "win"
    assert row["stop_moves"] and row["stop_moves"][0][1] == "4.85"
    assert row["slippage_vs_mid"] is not None and Dec(row["r_multiple"]) > 0
    assert tr.trade_id == row["trade_id"]
