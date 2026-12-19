"""Trader requests 2026-12-18: halts, stop cushions, auto-exit override, $2k virtual account, trade log."""
from decimal import Decimal as Dec

from tests.conftest import Clock, et_ts
from engine.main import handle_command
from engine.models import EntryPreview, Rejection, Side


def q(b, sym, bid, ask, n=1):
    for _ in range(n):
        b.set_quote(sym, bid, ask)


def long_abc(e, b, level="3.40", bid="3.68", ask="3.68"):
    q(b, "ABC", bid, ask)
    e.set_level("ABC", level)
    p = e.enter("ABC", Side.LONG)
    assert isinstance(p, EntryPreview), p
    return p


# ---- halts ---------------------------------------------------------------------------
def test_broker_halt_blocks_entries_and_nothing_executes(make_engine):
    e, b, *_ = make_engine()
    long_abc(e, b)
    b.set_halted("ABC", True, "LULD volatility pause")
    assert e.halted["ABC"] == "LULD volatility pause"
    assert any("TRADING HALTED" in a.text for a in e.alerts)
    e.set_level("ABC", "3.40")
    r = e.enter("ABC", Side.LONG)
    assert isinstance(r, Rejection) and "halted" in r.reason
    q(b, "ABC", "3.00", "3.00", 3)                          # through the stop, but halted: no fill
    assert e.trades["ABC"].held == 7
    b.set_halted("ABC", False)
    assert "ABC" not in e.halted
    q(b, "ABC", "3.00", "3.00", 3)                          # reopened: the stop works again
    assert "ABC" not in e.trades


def test_limit_state_detected_at_the_upper_band(make_engine):
    c = Clock(et_ts(10, 0))
    e, b, *_ = make_engine(clock=c)
    e._m("ABC").set_prev_close(Dec("4.00"))                  # 10% band
    b.print_trade("ABC", "5.00", 100, ts=et_ts(9, 31))       # opening print -> reference 5.00
    hb = e._m("ABC").halt_bands(c())
    assert hb.upper == Dec("5.50")
    q(b, "ABC", "5.50", "5.51")
    s = e.snapshot("ABC")
    assert s["limit_state"]["side"] == "up"
    assert any("LIMIT UP" in a.text for a in e.alerts)
    q(b, "ABC", "5.40", "5.41")
    assert e.snapshot("ABC")["limit_state"] is None


def test_opening_reference_is_the_first_regular_trade(make_engine):
    c = Clock(et_ts(9, 31))
    e, b, *_ = make_engine(clock=c)
    e._m("ABC").set_prev_close(Dec("4.00"))
    assert e._m("ABC").halt_bands(c()).reference == Dec("4.00")      # before the open: prior close
    b.print_trade("ABC", "6.00", 100, ts=et_ts(9, 30, 1))
    assert e._m("ABC").halt_bands(c()).reference == Dec("6.00")


# ---- cushions ------------------------------------------------------------------------
def test_level_keys_sit_beyond_the_level_by_the_spread(make_engine):
    e, b, *_ = make_engine()
    b.print_trade("ABC", "3.50", 100, ts=et_ts(9, 0))        # PM low 3.50
    b.print_trade("ABC", "3.90", 100, ts=et_ts(9, 1))        # PM high 3.90
    q(b, "ABC", "3.70", "3.75")                               # 5-cent spread
    r = handle_command(e, {"cmd": "level_key", "symbol": "ABC", "key": "X"})
    assert r["ok"] and e._u("ABC").trader_level == Dec("3.45")    # PM low − spread
    r = handle_command(e, {"cmd": "level_key", "symbol": "ABC", "key": "W"})
    assert r["ok"] and e._u("ABC").trader_level == Dec("3.95")    # PM high + spread
    q(b, "ABC", "3.70", "3.71")                               # 1-cent spread: 2-cent minimum
    handle_command(e, {"cmd": "level_key", "symbol": "ABC", "key": "X"})
    assert e._u("ABC").trader_level == Dec("3.48")


def test_current_minute_keys_and_ctrl_click_cushion(make_engine):
    e, b, *_ = make_engine()
    b.print_trade("ABC", "3.60", 100, ts=et_ts(10, 0, 1))
    b.print_trade("ABC", "3.80", 100, ts=et_ts(10, 0, 20))
    q(b, "ABC", "3.70", "3.71")
    handle_command(e, {"cmd": "level_key", "symbol": "ABC", "key": "CN"})
    assert e._u("ABC").trader_level == Dec("3.58")            # current 1-min low − 2c
    handle_command(e, {"cmd": "level_key", "symbol": "ABC", "key": "EN"})
    assert e._u("ABC").trader_level == Dec("3.82")
    handle_command(e, {"cmd": "level", "symbol": "ABC", "price": 3.5, "cushion": True})
    assert e._u("ABC").trader_level == Dec("3.48")
    handle_command(e, {"cmd": "level", "symbol": "ABC", "price": 3.5})          # dragged: exactly there
    assert e._u("ABC").trader_level == Dec("3.5")


# ---- 5R override ---------------------------------------------------------------------
def test_auto_exit_can_be_turned_off_for_the_trade(make_engine):
    e, b, *_ = make_engine()
    long_abc(e, b)
    assert e.trades["ABC"].target_price is not None
    r = handle_command(e, {"cmd": "auto_exit", "symbol": "ABC"})
    assert r["ok"] and e.trades["ABC"].target_price is None
    q(b, "ABC", "9.00", "9.00", 3)                            # far past 5R: still held
    assert e.trades["ABC"].held == 7
    handle_command(e, {"cmd": "auto_exit", "symbol": "ABC"})   # back on
    assert e.trades["ABC"].target_price is not None


# ---- virtual account, costs and the trade log ----------------------------------------
def test_paper_250k_is_traded_as_2000(make_engine):
    e, b, risk, c = make_engine(net_liq="250000")
    b.buying_power = Dec("1000000")
    assert risk.limits.normal_risk == Dec("2.00")
    q(b, "ABC", "3.68", "3.68")
    e.set_level("ABC", "3.64")                                 # 4 cents: risk wants 50 shares x 3.68 < $2,000...
    p = e.preview("ABC", Side.LONG)
    assert isinstance(p, EntryPreview) and p.shares == 50
    q(b, "ABC", "40.00", "40.00")                              # ...but 50 x $40 is over the $2,000 account
    e.set_level("ABC", "39.97")                                # 66 shares x $40 > $2,000
    p = e.preview("ABC", Side.LONG)
    assert isinstance(p, Rejection) and "buying power" in p.reason


def test_trade_log_has_entry_exit_prices_and_costs(make_engine):
    e, b, risk, c = make_engine()
    long_abc(e, b)
    q(b, "ABC", "3.80", "3.80")
    e.partial_exit("ABC", Dec("0.5"))
    q(b, "ABC", "3.90", "3.90")
    e.full_exit("ABC")
    q(b, "ABC", "3.90", "3.90", 3)
    j = e.journal[-1]
    assert Dec(j["avg"]) == Dec("3.68")
    assert Dec("3.80") <= Dec(j["exit_avg"]) <= Dec("3.90")
    assert Dec(j["costs"]) > 0 and Dec(j["net"]) == Dec(j["realized"]) - Dec(j["costs"])
    assert any("in 3.68 out" in a.text for a in e.alerts)
    assert Dec(risk.status()["virtual_balance"]) == Dec("2000") + Dec(j["net"])


def test_demo_feed_respects_bands_and_pauses(make_engine, monkeypatch):
    import asyncio
    import engine.main as main_mod
    c = Clock(et_ts(10, 0))
    e, b, *_ = make_engine(clock=c)
    e._m("ABC").set_prev_close(Dec("4.00"))
    b.print_trade("ABC", "5.00", 100, ts=et_ts(9, 31))           # reference 5.00 -> band 4.50 - 5.50
    t = {"now": et_ts(10, 0)}
    steps = {"n": 0}
    monkeypatch.setattr(main_mod.time, "time", lambda: t["now"])

    async def fake_sleep(s):
        t["now"] += 0.25
        c.t = t["now"]
        steps["n"] += 1
        if steps["n"] > 2000:                                       # ~8 minutes of demo time
            raise asyncio.CancelledError
    monkeypatch.setattr(main_mod.asyncio, "sleep", fake_sleep)

    class UpOnly:                                                   # a buyer that keeps pushing into the band
        def __init__(self, seed): pass
        def random(self): return 0.5
        def gauss(self, mu, sd): return 0.01
        def choice(self, xs): return xs[0]
        def uniform(self, a, b): return 0.0
        def randint(self, a, b): return a
    monkeypatch.setattr(main_mod.random, "Random", UpOnly)
    seen = []
    orig = b.set_halted

    def spy(sym, h, reason=""):
        seen.append((h, t["now"]))
        orig(sym, h, reason)
    b.set_halted = spy
    try:
        asyncio.run(main_mod.demo_feed(b, "ABC", Dec("5.80"), 1, engine=e, pause_s=300))
    except asyncio.CancelledError:
        pass
    assert seen and seen[0][0] is True                             # pinned at 5.50 for 15 s -> pause
    assert seen[1][0] is False and abs(seen[1][1] - seen[0][1] - 300) < 1   # reopened 5 minutes later
    assert all(a.text for a in e.alerts if "HALTED" in a.text)


# ---- 2026-12-18 (2): auto level at a fresh high, after-hours reference, tape, Level 2, chart payloads
def test_auto_level_at_a_fresh_high_is_still_usable(make_engine):
    e, b, *_ = make_engine()
    b.shortable["ABC"] = 100_000
    b.print_trade("ABC", "5.00", 100, ts=et_ts(10, 0))
    q(b, "ABC", "5.00", "5.01")
    p = e.preview("ABC", Side.SHORT)
    assert isinstance(p, EntryPreview) and p.auto_level and p.risk_level >= Dec("5.03")


def test_auto_level_uses_after_hours_extremes(make_engine):
    c = Clock(et_ts(17, 0))
    e, b, *_ = make_engine(clock=c)
    b.print_trade("ABC", "3.60", 100, ts=et_ts(10, 0))
    b.print_trade("ABC", "3.20", 100, ts=et_ts(11, 0))       # regular LOD 3.20
    b.print_trade("ABC", "1.50", 100, ts=et_ts(16, 30))      # after hours low 1.50
    b.print_trade("ABC", "1.55", 100, ts=et_ts(16, 40))
    q(b, "ABC", "1.54", "1.55")
    p = e.preview("ABC", Side.LONG)
    assert isinstance(p, EntryPreview) and p.auto_level and p.risk_level == Dec("1.48")


def test_tape_marks_buys_and_sells(make_engine):
    e, b, *_ = make_engine()
    q(b, "ABC", "3.00", "3.02")
    b.print_trade("ABC", "3.02", 300, ts=et_ts(10, 0, 1))
    b.print_trade("ABC", "3.00", 200, ts=et_ts(10, 0, 2))
    assert [t[3] for t in e._m("ABC").tape][-2:] == ["buy", "sell"]


def test_book_and_chart_payloads(make_engine):
    from engine.main import bars_payload, book_payload
    e, b, *_ = make_engine()
    for i in range(40):
        b.print_trade("ABC", str(3 + i / 100), 100, ts=et_ts(10, 0) + i * 60)
    q(b, "ABC", "3.38", "3.40")
    assert book_payload(e, "ABC")["book"] is None             # no Level 2 until it is subscribed
    b.subscribe_depth("ABC")
    bk = book_payload(e, "ABC")
    assert bk["book"]["bids"][0][0] == 3.38 and bk["book"]["asks"][0][0] == 3.40 and len(bk["tape"]) == 40
    bp = bars_payload(e, "ABC")
    assert len(bp["15m"]) == 3 and bp["15m"][0]["high"] == 3.14
    assert len(bp["1d"]) == 1 and bp["1d"][0]["low"] == 3.0


def test_intraday_history_sets_all_session_levels(make_engine):
    e, b, *_ = make_engine(clock=Clock(et_ts(17, 0)))
    m = e._m("ABC")
    b.print_trade("ABC", "3.50", 100, ts=et_ts(17, 0))               # live trading already started
    hist = [(et_ts(4, 0), 2.0, 2.2, 1.9, 2.1, 1000), (et_ts(8, 0), 2.1, 2.6, 2.0, 2.5, 1000),
            (et_ts(9, 30), 2.5, 3.4, 2.4, 3.3, 5000), (et_ts(15, 59), 3.3, 3.6, 3.2, 3.5, 5000),
            (et_ts(16, 30), 3.5, 3.7, 3.4, 3.5, 900), (et_ts(17, 0), 9, 9, 9, 9, 1)]   # last one overlaps live: ignored
    assert m.seed_history(hist) == 5
    assert (m.pm_high, m.pm_low) == (Dec("2.6"), Dec("1.9"))
    assert (m.hod, m.lod) == (Dec("3.6"), Dec("2.4"))
    assert (m.ah_high, m.ah_low) == (Dec("3.7"), Dec("3.4"))
    assert m.bars_1m.bars[0].t == int(et_ts(4, 0)) and m.vwap is not None
