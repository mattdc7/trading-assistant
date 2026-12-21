"""Journal (trader request 2026-12-20): session trades, day sheet, month calendar, ticker log, fee lines."""
from decimal import Decimal as Dec

from tests.conftest import Clock, et_ts
from engine import journal as J
from engine.main import handle_command, journal_command
from engine.models import Side


def two_trades(e, b, c):
    b.set_quote("ABC", "5.00", "5.01")
    e.set_level("ABC", "4.80")
    e.enter("ABC", Side.LONG)                       # trade 1: 10 shares
    c.t += 30
    b.set_quote("ABC", "5.20", "5.21")
    e.partial_exit("ABC", Dec("0.5"))               # 1a
    b.set_quote("ABC", "5.20", "5.21")
    c.t += 30
    e.full_exit("ABC")                              # 1b
    b.set_quote("ABC", "5.20", "5.21")
    c.t += 60
    b.set_quote("ABC", "5.10", "5.11")
    e.set_level("ABC", "4.90")
    e.enter("ABC", Side.LONG)                       # trade 2
    c.t += 30
    b.set_quote("ABC", "5.00", "5.01")
    e.full_exit("ABC")                              # 2a
    b.set_quote("ABC", "5.00", "5.01")


def test_reg_fees_on_sales_only(cfg):
    assert J.reg_fees("BUY", 100, Dec("5"), cfg) == (0, 0)
    sec, taf = J.reg_fees("SELL", 1000, Dec("5"), cfg)
    assert sec == Dec("0.1030") and taf == Dec("0.1950")
    assert J.reg_fees("SELL", 1_000_000, Dec("1"), cfg)[1] == Dec("9.79")    # TAF cap per trade


def test_session_trades_numbered_entries_and_lettered_exits(make_engine):
    c = Clock(et_ts(10, 0))
    e, b, *_ = make_engine(clock=c)
    two_trades(e, b, c)
    st = J.session_trades(e.store, e.clock, "ABC", "2026-12-14")
    assert [t["n"] for t in st] == [1, 2]
    assert [x["label"] for x in st[0]["entries"]] == ["1"]
    assert [x["label"] for x in st[0]["exits"]] == ["1a", "1b"]
    assert [x["label"] for x in st[1]["exits"]] == ["2a"]
    assert st[0]["net"] is not None and not st[0]["open"]
    r = handle_command(e, {"cmd": "session_trades", "symbol": "ABC"})
    assert r["ok"] and len(r["trades"]) == 2


def test_day_sheet_and_month_calendar(make_engine):
    c = Clock(et_ts(10, 0))
    e, b, *_ = make_engine(clock=c)
    two_trades(e, b, c)
    rows = J.day_rows(e.store, e.clock, "2026-12-14")
    r = rows[0]
    assert r["symbol"] == "ABC" and r["trades"] == 2 and r["side"] == "long"
    assert r["bought"] == r["sold"] and r["net_shares"] == 0
    assert r["sec"] > 0 and r["finra"] > 0 and r["comm"] >= 0
    j = e.store.journal_rows()
    realized = sum(float(x["realized"]) for x in j)
    assert abs(r["realized"] - realized) < 1e-6
    m = J.month(e.store, e.clock, 2026, 12)
    day = [d for w in m["weeks"] for d in w["days"] if d["date"] == "2026-12-14"][0]
    assert day["symbols"] == 1 and abs(day["net"] - sum(float(x["net"]) for x in j)) < 0.01
    assert m["totals"]["trades"] == 2 and m["totals"]["wins"] == 1 and m["totals"]["losses"] == 1
    assert m["totals"]["largest_profit"] > 0 > m["totals"]["largest_loss"]
    J.set_note(e.store, "month", "2026-12", "data_software", "30")
    m2 = J.month(e.store, e.clock, 2026, 12)
    assert abs(m2["costs"]["net"] - (m["costs"]["net"] - 30)) < 1e-9
    assert m2["weeks"][0]["days"][0]["date"] == "2026-11-30"          # Monday of the first week


def test_ticker_log_scanned_and_traded(make_engine):
    c = Clock(et_ts(10, 0))
    e, b, *_ = make_engine(clock=c)
    e._m("ABC").set_prev_close(Dec("4.00"))
    b.print_trade("ABC", "4.90", 1000, ts=et_ts(8, 0))
    b.print_trade("ABC", "5.00", 2000, ts=et_ts(9, 45))
    two_trades(e, b, c)
    e._m("XYZ").set_prev_close(Dec("1.00"))
    b.print_trade("XYZ", "1.40", 500, ts=et_ts(9, 50))
    for s in ("ABC", "XYZ"):
        J.save_ticker_log(e.store, "2026-12-14", s, J.live_ticker_snapshot(e, s))
    rows = {r["symbol"]: r for r in J.ticker_log(e.store, e.clock, "2026-12-14")}
    assert rows["XYZ"]["setup_auto"] == ""                           # no daily bars in the test: no day type
    J.set_note(e.store, "ticker", "2026-12-14:ABC", "setup", "OEGU")
    rows = {r["symbol"]: r for r in J.ticker_log(e.store, e.clock, "2026-12-14")}
    a, x = rows["ABC"], rows["XYZ"]
    assert a["traded"] and a["ls"] == "L" and a["setup"] == "OEGU" and a["vol_pm"] == 1000 and a["time_entry"] == "10:00:00"
    assert a["pm_high"] == 4.9 and abs(a["pct_pm_high"] - 0.225) < 1e-9 and a["open"] == 5.0 and abs(a["pct_open"] - 0.25) < 1e-9
    assert "x" not in a and a["date"] == "2026-12-14"
    assert a["gross"] is not None and a["comm_per_share"] is not None and a["broker"] == "IBKR"
    assert not x["traded"] and x["high"] == 1.4 and x["gross"] is None


def test_journal_note_rejects_unknown_fields(make_engine):
    e, *_ = make_engine()
    assert not journal_command(e, "journal_note", {"scope": "ticker", "key": "k", "field": "evil", "value": 1})["ok"]
    assert journal_command(e, "journal_note", {"scope": "month", "key": "2026-12", "field": "paid_interest", "value": 2})["ok"]


def test_thumbnail_saved_for_a_closed_trade(make_engine, tmp_path, monkeypatch):
    c = Clock(et_ts(10, 0))
    e, b, *_ = make_engine(clock=c)
    two_trades(e, b, c)
    monkeypatch.chdir(tmp_path)
    tid = e.store.journal_rows()[0]["trade_id"]
    png = "data:image/png;base64,iVBORw0KGgo="
    assert journal_command(e, "thumb", {"trade_id": tid, "png": png})["ok"]
    assert (tmp_path / "data" / "thumbs" / f"{tid}.png").exists()
    assert e.store.journal_rows()[0]["thumb"].endswith(f"{tid}.png")
    assert not journal_command(e, "thumb", {"trade_id": tid, "png": "javascript:x"})["ok"]


def test_day_types():
    from engine.daytype import classify, for_side
    red3 = [{"close": c} for c in (5.0, 4.5, 4.0, 3.5)]
    assert classify(red3, 3.5, 3.6, 4.2)["tags"] == ["FGD"]
    green1 = [{"close": c} for c in (4.0, 3.5, 4.5)]
    assert "SGD" in classify(green1, 4.5, 4.6, 5.0)["tags"]
    assert "FRD" in classify(green1, 4.5, 4.4, 4.0)["tags"]
    t = classify(green1, 4.5, 6.3, 5.6)["tags"]           # gapped 40% after a green day, faded 11% under the open
    assert "OEGU" in t and "GnC" in t and "SGD" in t
    assert "OEGD" in classify(green1, 4.5, 3.2, 3.4)["tags"]
    assert for_side(["SGD", "OEGU", "GnC"], "short") == ["OEGU", "GnC"]
    assert for_side(["SGD", "OEGU"], "long") == ["SGD"]
    assert classify([], 1.0, 1.1, 1.3)["tags"] == []                # no daily history: no green/red-day guess


def test_day_stats_story(make_engine):
    from engine.daytype import day_stats
    e, *_ = make_engine(clock=Clock(et_ts(17, 0)))
    c = e.clock
    bars = [{"time": et_ts(8, 0), "open": 1.1, "high": 1.3, "low": 1.0, "close": 1.2, "volume": 100},
            {"time": et_ts(9, 30), "open": 1.25, "high": 1.6, "low": 1.2, "close": 1.5, "volume": 500},
            {"time": et_ts(10, 0), "open": 1.5, "high": 1.55, "low": 1.1, "close": 1.2, "volume": 400},
            {"time": et_ts(15, 59), "open": 1.2, "high": 1.3, "low": 1.15, "close": 1.25, "volume": 300},
            {"time": et_ts(16, 30), "open": 1.25, "high": 1.4, "low": 1.2, "close": 1.3, "volume": 50}]
    s = day_stats(bars, c, 1.0)
    assert s["pm_high"] == 1.3 and s["open"] == 1.25 and s["hod"] == 1.6 and s["low_after_hod"] == 1.1
    assert s["close"] == 1.25 and s["ah_high"] == 1.4 and s["vol_pm"] == 100 and s["vol_reg"] == 1200
    assert abs(s["pct_hod"] - 0.6) < 1e-9 and abs(s["pct_low_from_hod"] - (1.1 / 1.6 - 1)) < 1e-4
    assert abs(s["pct_close_from_high"] - (1.25 / 1.6 - 1)) < 1e-4


def test_growth_and_shots(make_engine, tmp_path, monkeypatch):
    c = Clock(et_ts(10, 0))
    e, b, *_ = make_engine(clock=c)
    two_trades(e, b, c)
    g = J.growth(e.store, e.clock, 2000)
    j = e.store.journal_rows()
    assert len(g["trades"]) == 2 and abs(g["balance"] - (2000 + sum(float(x["net"]) for x in j))) < 0.01
    assert g["days"][0]["trades"] == 2
    monkeypatch.chdir(tmp_path)
    png = "data:image/png;base64,iVBORw0KGgo="
    assert journal_command(e, "day_shot", {"symbol": "ABC", "day": "2026-12-14", "n": 1, "png": png})["ok"]
    assert not journal_command(e, "day_shot", {"symbol": "ABC", "day": "../../x", "n": 1, "png": png})["ok"]
    assert J.shots("2026-12-14") == {"ABC": {"1": "data/shots/2026-12-14/ABC_1.png"}}
    r = journal_command(e, "chart_data", {"symbol": "ABC", "day": "2026-12-14"})
    assert r["ok"] and len(r["trades"]) == 2
