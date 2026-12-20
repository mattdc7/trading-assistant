"""Trader requests 2026-12-19: borrow tracking, execution journal (slippage vs decision), LULD risk on the trade."""
from decimal import Decimal as Dec
from types import SimpleNamespace as NS

from tests.conftest import Clock, et_ts
from engine.borrow import BorrowTracker, ShortFile, overnight_cost, parse_short_file, sample_symbols
from engine.halts import Bands, band_risk
from engine.models import Action, EntryPreview, Fill, Role, Side
from engine.recorder import Writer

FILE = """#BOF|2026.12.19|10:15:02
#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|
ABC|USD|ABC CORP|123|US0000000001|-45.2|49.98|>10000000|
XYZ|USD|XYZ INC|456|US0000000002|0.0|NA|0|
#EOF|2
"""


def test_parse_ibkr_short_file():
    stamp, rows = parse_short_file(FILE)
    assert stamp == "2026.12.19 10:15:02"
    assert rows["ABC"].fee_rate == 49.98 and rows["ABC"].available == 10_000_000
    assert rows["XYZ"].fee_rate is None and rows["XYZ"].available == 0


def test_short_file_poll_notices_new_files():
    texts = [FILE, FILE, FILE.replace("10:15:02", "10:30:01")]
    sf = ShortFile(fetch=lambda: texts.pop(0))
    assert sf.poll() and not sf.poll() and sf.poll()
    assert [c[1] for c in sf.changes] == ["2026.12.19 10:15:02", "2026.12.19 10:30:01"]


def test_borrow_samples_changes_and_patterns(make_engine):
    c = Clock(et_ts(10, 0))
    e, b, *_ = make_engine(clock=c)
    e._m("ABC").set_prev_close(Dec("2.00"))
    w = Writer(":memory:", threaded=False)
    texts = [FILE]
    bt = BorrowTracker(e.cfg, e, w, ShortFile(fetch=lambda: texts[0]))
    bt.file.poll()
    b.shortable["ABC"] = 50_000
    for i, (px, sh) in enumerate((("3.00", 50_000), ("3.10", 50_000), ("3.20", 20_000))):
        c.t = et_ts(10, 0, 5 * i)
        b.set_quote("ABC", px, px)
        b.print_trade("ABC", px, 100, ts=c.t)
        b.shortable["ABC"] = sh
        bt.sample(["ABC"])
    rows = w.query("SELECT price, pct_up, shortable_shares, fee_rate FROM borrow_samples ORDER BY ts")
    assert len(rows) == 3 and rows[0][1] == 0.5 and rows[0][3] == 49.98 and rows[2][2] == 20_000
    ch = w.query("SELECT field, old, new FROM borrow_changes")
    assert ("shortable_shares", "50000", "20000") in ch
    p = bt.patterns("ABC")
    assert p["by_time"]["10:00"]["n"] == 3 and "50%+" in p["by_pct_up"]
    snap = bt.snapshot("ABC")
    assert snap["fee_rate"] == 49.98 and snap["file_time"] == "2026.12.19 10:15:02"


def test_sampling_starts_once_a_move_has_begun(make_engine):
    e, *_ = make_engine()
    tracker = NS(watched={"A": NS(symbol="A", max_pct=Dec("0.40")), "B": NS(symbol="B", max_pct=Dec("0.05"))})
    assert sample_symbols(e, tracker, ["F"], 0.15) == ["F", "A"]


def test_overnight_borrow_cost():
    assert abs(overnight_cost(100, 3.00, 36.0) - 306 * 0.36 / 360) < 1e-9
    assert overnight_cost(100, 3.0, None) is None


# ---- execution journal -------------------------------------------------------------------------
def test_every_fill_is_measured_against_the_decision_price(make_engine):
    e, b, *_ = make_engine()
    b.set_quote("ABC", "5.00", "5.01")
    e.set_level("ABC", "4.80")
    assert isinstance(e.enter("ABC", Side.LONG), EntryPreview)
    tr = e.trades["ABC"]
    ex = e.store.executions()
    assert ex[0]["role"] == "entry" and Dec(ex[0]["decision"]) == Dec("5.01") and ex[0]["decision_basis"] == "bid/ask at decision"
    assert ex[0]["slip_per_share"] is not None and ex[0]["session"] == "regular"
    # a stop fill is measured from the stop price
    o = e._main_stop("ABC")
    e._record_execution("ABC", o, Fill(o.order_id, "ABC", Action.SELL, 2, Dec("4.77")), tr)
    row = e.store.executions()[-1]
    assert row["decision_basis"] == "stop price" and Dec(row["decision"]) == Dec("4.8")
    assert Dec(row["slip_per_share"]) == Dec("0.03") and Dec(row["slip_dollars"]) == Dec("0.06")
    assert tr.slip_exit == Dec("0.06")
    st = e.execution_stats()
    assert st["stop/regular"]["slip_cents_avg"] == 3.0


def test_exit_slippage_lands_in_the_journal(make_engine):
    e, b, *_ = make_engine()
    b.set_quote("ABC", "5.00", "5.01")
    e.set_level("ABC", "4.80")
    e.enter("ABC", Side.LONG)
    b.set_quote("ABC", "5.20", "5.21")
    e.full_exit("ABC")
    b.set_quote("ABC", "5.20", "5.21")
    row = e.store.journal_rows()[-1]
    assert row["slip_total"] is not None and row["latency_avg_s"] is not None
    roles = [x["role"] for x in e.store.executions()]
    assert roles[0] == "entry" and roles[-1] == "exit"


# ---- LULD effect on the trade -----------------------------------------------------------------
def test_band_risk_stop_beyond_band_and_gap_estimate():
    bands = Bands(Dec("4.50"), Dec("5.50"), Dec("5.00"), "10%", "regular")
    r = band_risk(Side.LONG, Dec("4.80"), Dec("4.40"), Dec("0.40"), bands, Dec("0.10"))
    assert r["stop_beyond_band"] and abs(r["loss_band_r"] - 0.75) < 1e-9
    assert abs(r["gap_reopen"] - 4.05) < 1e-9 and abs(r["gap_loss_r"] - 1.875) < 1e-9
    assert abs(r["gain_band_r"] - 1.75) < 1e-9
    r = band_risk(Side.SHORT, Dec("5.20"), Dec("5.40"), Dec("0.20"), bands, Dec("0.10"))
    assert not r["stop_beyond_band"] and "gap_loss_r" not in r and abs(r["loss_band_r"] - 1.5) < 1e-9


def test_preview_and_position_carry_band_risk(make_engine):
    c = Clock(et_ts(10, 0))
    e, b, *_ = make_engine(clock=c)
    e._m("ABC").set_prev_close(Dec("5.00"))
    b.print_trade("ABC", "5.00", 100, ts=et_ts(9, 31))
    b.set_quote("ABC", "5.00", "5.01")
    e.set_level("ABC", "4.40")                               # below the 4.50 lower band
    s = e.snapshot("ABC")
    br = s["previews"]["long"]["band_risk"]
    assert br["stop_beyond_band"] and br["gap_loss_r"] > 1
    e.enter("ABC", Side.LONG)
    assert e.snapshot("ABC")["position"]["band_risk"]["stop_beyond_band"]
