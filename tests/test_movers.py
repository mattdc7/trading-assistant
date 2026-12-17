"""Mover tracker: every ticker up 30%+ is watched and recorded whether or not it is traded."""
from decimal import Decimal as Dec

from engine.models import Side
from engine.movers import MoverStore, MoverTracker, SimScanner
from tests.conftest import Clock, et_ts


def setup(make_engine, start=et_ts(9, 35)):
    clock = Clock(start)
    e, b, r, c = make_engine(clock=clock)
    sc = SimScanner()
    store = MoverStore(":memory:")
    subs = []
    mt = MoverTracker(e.cfg, e, sc, store, subscribe=subs.append)
    return e, b, mt, sc, store, subs, clock


def feed(b, clock, sym, prices, step=1.0):
    for px in prices:
        clock.t += step
        b.print_trade(sym, str(px), 100, ts=clock.t)


def test_scanner_finds_and_records_untraded_mover(make_engine):
    e, b, mt, sc, store, subs, clock = setup(make_engine)
    sc.set("RUN", "2.40", "2.00")              # +20%: watched, not yet a mover
    sc.set("FLAT", "2.05", "2.00")             # +2.5%: ignored
    mt.poll()
    assert subs == ["RUN"]
    feed(b, clock, "RUN", ["2.40", "2.50", "2.61", "2.70"] + ["2.70"] * 70)
    w = mt.watched["RUN"]
    assert w.mover_since is not None and w.max_pct == Dec("0.35")
    assert any("new mover" in a.text and "RUN" == a.symbol for a in e.alerts)
    assert store.db.execute("SELECT COUNT(*) FROM bars WHERE symbol='RUN' AND tf='5s'").fetchone()[0] > 5
    assert store.db.execute("SELECT COUNT(*) FROM bars WHERE symbol='RUN' AND tf='1m'").fetchone()[0] >= 1
    kinds = [r[0] for r in store.db.execute("SELECT kind FROM signals WHERE symbol='RUN'")]
    assert "mover" in kinds
    assert "RUN" not in e.trades                # never traded, still recorded


def test_tight_band_flag_for_prior_close_above_3(make_engine):
    e, b, mt, sc, store, subs, clock = setup(make_engine)
    sc.set("HI", "4.50", "3.20")
    sc.set("LO", "4.50", "2.80")
    mt.poll()
    feed(b, clock, "HI", ["4.50"])
    feed(b, clock, "LO", ["4.50"])
    snap = {r["symbol"]: r for r in mt.snapshot()}
    assert snap["HI"]["tight_band"] and snap["HI"]["band"][2] == "10%"
    assert not snap["LO"]["tight_band"] and snap["LO"]["band"][2] == "20%"
    assert any("tight 10% halt band" in a.text for a in e.alerts if a.symbol == "HI")


def test_missed_opportunity_outcomes(make_engine):
    e, b, mt, sc, store, subs, clock = setup(make_engine)
    sc.set("RUN", "3.00", "2.00")
    mt.poll()
    feed(b, clock, "RUN", ["3.00", "3.20", "3.40"])           # new HODs
    feed(b, clock, "RUN", [3.40 - i * 0.01 for i in range(1, 120)], step=20)   # fades for ~40 minutes
    rows = store.db.execute("SELECT kind, outcomes, traded FROM signals WHERE symbol='RUN' AND kind='new_hod'").fetchall()
    assert rows
    import json
    out = json.loads(rows[-1][1])
    assert set(out) == {"60s", "300s", "900s", "1800s"}
    assert Dec(out["1800s"]["max_down_pct"]) < 0
    assert rows[-1][2] == 0


def test_reversion_and_retrace_signals(make_engine):
    e, b, mt, sc, store, subs, clock = setup(make_engine)
    sc.set("RUN", "4.00", "2.00")
    mt.poll()
    feed(b, clock, "RUN", ["4.00", "3.55", "2.95"])           # -11%, -26% from 4.00; 50% retrace at 3.00
    kinds = [r[0] for r in store.db.execute("SELECT kind FROM signals WHERE symbol='RUN'")]
    assert kinds.count("reversion_touch") == 2 and "retrace_50" in kinds


def test_doubling_alert_at_1535(make_engine):
    e, b, mt, sc, store, subs, clock = setup(make_engine, start=et_ts(15, 30))
    sc.set("LO", "4.50", "2.80")
    sc.set("HI", "4.50", "3.20")
    mt.poll()
    feed(b, clock, "LO", ["4.50"])
    feed(b, clock, "HI", ["4.50"])
    clock.t = et_ts(15, 36)
    mt.poll()
    msg = [a.text for a in e.alerts if "double" in a.text]
    assert msg and "LO" in msg[0] and "HI" not in msg[0]


def test_traded_flag(make_engine):
    e, b, mt, sc, store, subs, clock = setup(make_engine)
    sc.set("RUN", "3.00", "2.00")
    mt.poll()
    b.print_trade("RUN", "2.00", 100, ts=et_ts(9, 31))
    feed(b, clock, "RUN", ["3.00"])
    b.set_quote("RUN", "3.00", "3.00")
    e.set_level("RUN", "2.80")
    e.enter("RUN", Side.LONG)
    feed(b, clock, "RUN", ["3.10"], step=60)
    row = store.db.execute("SELECT traded FROM signals WHERE symbol='RUN' AND kind='new_hod' ORDER BY ts DESC").fetchone()
    assert row[0] == 1
