"""Phases 4 and 5 (SPEC §15): data recording and storage policy, multi-day runs, Alpaca, order flow, macro alerts,
catalysts, SEC dilution scorer and filing alerts, mover scoring."""
import datetime as dt
import gzip
import json
from decimal import Decimal as Dec
from types import SimpleNamespace as NS

from tests.conftest import Clock, et_ts
from engine.alpaca import AlpacaData, AlpacaScanner, backfill
from engine.catalyst import classify
from engine.intel import Intel, market_bars_for
from engine.macro import Macro, evaluate
from engine.models import Quote
from engine.orderflow import OrderFlow, classify as side_of
from engine.recorder import RawTrades, Recorder, Writer
from engine.runs import current_run, run_state
from engine.scoring import MoverHistory, label_day, score
from engine.sec import (EdgarClient, Filing, FilingWatch, cash_and_burn, parse_submissions, score_dilution,
                        shares_outstanding, strip_html)


# ---- order flow -------------------------------------------------------------------------------
def test_trade_classification_against_the_quote():
    q = Quote(Dec("1.00"), Dec("1.02"))
    assert side_of(Dec("1.02"), q, None) == "buy"
    assert side_of(Dec("1.00"), q, None) == "sell"
    assert side_of(Dec("1.015"), q, None) == "buy"
    assert side_of(Dec("1.01"), q, Dec("1.00")) == "buy"          # midpoint: tick rule
    assert side_of(Dec("1.01"), None, Dec("1.02")) == "sell"


def test_delta_cum_delta_bars_and_quote_imbalance():
    f = OrderFlow()
    f.on_quote(Quote(Dec("1.00"), Dec("1.01"), 100.0, 300, 100))   # bids heavy: +0.5
    f.on_trade(100.2, "1.01", 500)
    f.on_trade(100.5, "1.00", 200)
    f.on_trade(101.1, "1.01", 100)                                 # completes the 100 s bar
    assert f.cum_delta == 400
    done = dict(f.completed)["1s"]
    assert (done.buy, done.sell, done.delta) == (500, 200, 300)
    assert done.qimb == 0.5
    assert f.delta_over(101.2, 2) == 400
    assert f.imbalance(101.2, 2) < 0                               # more buying than selling
    assert f.point_of_control() == Dec("1.01")


def test_absorption():
    f = OrderFlow()
    f.on_quote(Quote(Dec("2.00"), Dec("2.01")))
    for i in range(30):
        f.on_trade(10 + i, "2.00", 1000)                           # heavy selling at the bid, price holds
    assert f.absorption(40, 60) == "sell absorbed"


# ---- recorder and storage policy -------------------------------------------------------------
def test_recorder_writes_flow_bars_raw_trades_and_borrow(make_engine, tmp_path):
    e, b, *_ = make_engine()
    w = Writer(":memory:", threaded=False)
    raw = RawTrades(tmp_path / "raw")
    rec = Recorder(e.cfg, e, w, raw, tracked=lambda: {"ABC"}, data_dir=tmp_path)
    b.set_quote("ABC", "1.00", "1.01")
    for i in range(70):
        b.print_trade("ABC", "1.01" if i % 2 else "1.00", 100, ts=et_ts(10, 0, 0) + i)
    b.print_trade("XYZ", "5.00", 100, ts=et_ts(10, 1, 15))             # not tracked: not recorded
    rows = w.query("SELECT tf, COUNT(*) FROM flow_bars GROUP BY tf")
    got = dict(rows)
    assert got["1s"] >= 60 and got["5s"] >= 12 and got["1m"] == 1
    assert not w.query("SELECT * FROM flow_bars WHERE symbol='XYZ'")
    rec.maintenance()
    day = dt.date(2026, 12, 14).isoformat()
    with gzip.open(tmp_path / "raw" / day / "ABC.csv.gz", "rt") as fh:
        lines = fh.read().splitlines()
    assert len(lines) == 70 and lines[0].count(",") == 3
    b.shortable["ABC"] = 5000
    rec.maintenance()
    rec.maintenance()
    assert [r[0] for r in w.query("SELECT shortable FROM borrow WHERE symbol='ABC'")] == [0, 5000]
    assert w.query("SELECT COUNT(*) FROM storage_log")[0][0] == 1


def test_raw_trades_purged_after_90_days(tmp_path):
    r = RawTrades(tmp_path)
    for d in ("2026-08-01", "2026-12-01", "notaday"):
        (tmp_path / d).mkdir()
    gone = r.purge(dt.date(2026, 12, 14), 90)
    assert gone == ["2026-08-01"] and (tmp_path / "2026-12-01").exists() and (tmp_path / "notaday").exists()


def test_low_disk_space_warns_once_a_day(make_engine, tmp_path, monkeypatch):
    e, *_ = make_engine()
    import engine.recorder as R
    monkeypatch.setattr(R, "free_pct", lambda p: 0.10)
    rec = Recorder(e.cfg, e, Writer(":memory:", threaded=False), None, data_dir=tmp_path)
    rec.maintenance()
    rec._last_maint = 0
    rec.maintenance()
    assert sum("disk space low" in a.text for a in e.alerts) == 1


# ---- multi-day runs (SPEC §11 examples) -------------------------------------------------------
def days(closes, start=1.0):
    out, prev = [], start
    for i, c in enumerate([start] + closes):
        out.append({"time": i * 86400, "open": prev, "high": max(prev, c), "low": min(prev, c), "close": c})
        prev = c
    return out


def test_run_percent_is_compounded():
    r = run_state(days([1.40, 1.61]), today_counts=False)              # +40% then +15%
    assert r.day == 2 and abs(r.to_json()["run_pct"] - 0.61) < 1e-9
    r = run_state(days([1.40, 1.26, 1.512]), today_counts=False)       # +40%, -10%, +20%
    assert abs(r.to_json()["run_pct"] - 0.512) < 1e-9 and r.day == 3


def test_run_ends_on_three_red_days_or_half_the_gain():
    assert run_state(days([1.40, 1.35, 1.30, 1.25])) is None            # 3 red days
    assert run_state(days([2.0, 1.45])) is None                         # closed 55% off the gain
    assert run_state(days([2.0, 1.7])).day == 3                         # still running, today is Day 3


def test_intraday_half_retrace_only_warns():
    j = current_run(days([2.0]), 2.0, 1.4, 2.0)
    assert j["warning"] and j["day"] == 2
    j = current_run(days([1.05]), Dec("1.05"), Dec("1.50"), Dec("1.50"))   # Day 1 today
    assert j["day"] == 1 and abs(j["run_pct"] - (1.5 / 1.05 - 1)) < 1e-9


# ---- Alpaca ---------------------------------------------------------------------------------
def test_alpaca_disabled_without_keys_and_paginates():
    assert not AlpacaData(key="", secret="").enabled
    pages = [{"bars": [{"t": "2026-12-14T14:30:00Z", "o": 1, "h": 2, "l": 1, "c": 2, "v": 10}], "next_page_token": "x"},
             {"bars": [{"t": "2026-12-14T14:31:00Z", "o": 2, "h": 3, "l": 2, "c": 3, "v": 5}], "next_page_token": None}]
    calls = []

    def fetch(url, headers):
        calls.append(url)
        assert headers["APCA-API-KEY-ID"] == "k"
        return pages[len(calls) - 1]
    a = AlpacaData("k", "s", fetch=fetch)
    bars = a.bars("ABC", dt.datetime(2026, 12, 14, tzinfo=dt.timezone.utc), dt.datetime(2026, 12, 15, tzinfo=dt.timezone.utc))
    assert len(bars) == 2 and "page_token=x" in calls[1]
    w = Writer(":memory:", threaded=False)
    pages2 = [{"bars": [{"t": "2026-12-14T14:30:00Z", "o": 1, "h": 2, "l": 1, "c": 2, "v": 10}]}]
    a2 = AlpacaData("k", "s", fetch=lambda u, h: pages2[0])
    from engine.sessions import ET
    assert backfill(a2, w, ["ABC"], dt.date(2026, 12, 14), ET) == 1


def test_alpaca_fallback_scanner_rows():
    a = AlpacaData("k", "s", fetch=lambda u, h: {"gainers": [{"symbol": "UP", "price": 3.0, "percent_change": 50.0}]})
    sc = AlpacaScanner(a)
    sc.refresh()
    row = sc.poll()[0]
    assert row.symbol == "UP" and row.prev_close == Dec("2.0")


# ---- catalysts ------------------------------------------------------------------------------
def test_catalyst_keyword_rules():
    assert classify(["XYZ Announces FDA Fast Track Designation"])["primary"] == "FDA and clinical results"
    assert classify(["XYZ Prices $5 Million Registered Direct Offering"])["primary"] == "offerings and dilution filings"
    assert classify(["XYZ awarded $20M Army contract"])["primary"].startswith("contracts")
    assert classify(["XYZ announces 1-for-20 reverse stock split"])["primary"] == "reverse split"
    assert classify(["Quarterly update"])["primary"] == "no identifiable news"
    assert classify(["XYZ to be acquired by BigCo for $4 per share"])["primary"] == "M&A and buyouts"


# ---- SEC ----------------------------------------------------------------------------------------
SUB = {"cik": 1234, "name": "Tiny Bio", "sic": "2834", "sicDescription": "Pharmaceutical Preparations",
       "filings": {"recent": {
           "accessionNumber": ["0001-26-000005", "0001-26-000004", "0001-26-000003", "0001-26-000002", "0001-26-000001"],
           "form": ["424B4", "8-K", "S-3", "10-Q", "424B5"],
           "filingDate": ["2026-12-10", "2026-12-01", "2026-09-01", "2026-11-10", "2026-06-01"],
           "acceptanceDateTime": ["2026-12-10T07:01:02.000Z"] * 5,
           "primaryDocument": ["a.htm", "b.htm", "c.htm", "d.htm", "e.htm"],
           "items": ["", "3.01", "", "", ""]}}}

TEXTS = {
    "0001-26-000005": "Tiny Bio announces pricing of registered direct offering at a price of $2.10 per share. "
                      "Each warrant has an exercise price of $2.00 per share.",
    "0001-26-000004": "On December 1 the company received a deficiency letter regarding the minimum bid price.",
    "0001-26-000003": "We may offer securities with an aggregate offering price of up to $50 million. General "
                      "Instruction I.B.6 limits sales to one-third of our public float.",
    "0001-26-000002": "There is substantial doubt about our ability to continue as a going concern.",
    "0001-26-000001": "At-the-market sales agreement: aggregate offering price of up to $10 million. "
                      "Minimum sales price of $1.50 per share.",
}

FACTS = {"facts": {"dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [
    {"end": "2026-06-30", "val": 9_000_000, "filed": "2026-08-10", "form": "10-Q"},
    {"end": "2026-09-30", "val": 12_000_000, "filed": "2026-11-10", "form": "10-Q"}]}}},
    "us-gaap": {"CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [{"end": "2026-09-30", "val": 3_000_000}]}},
                "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [
                    {"start": "2026-07-01", "end": "2026-09-30", "val": -2_000_000}]}}}}}


def test_parse_submissions_and_facts():
    fl, info = parse_submissions(SUB)
    assert fl[0].form == "424B4" and info["sic"] == "2834"
    assert fl[0].url == "https://www.sec.gov/Archives/edgar/data/1234/000126000005/a.htm"
    assert shares_outstanding(FACTS) == (12_000_000, "2026-09-30")
    cash, burn = cash_and_burn(FACTS)
    assert cash == 3e6 and 1.9e6 < burn < 2.1e6
    assert strip_html("<p>a&amp;b</p><script>x</script>") .strip() == "a&b"


def test_dilution_score_finds_each_type():
    fl, _ = parse_submissions(SUB)
    rep = score_dilution("TINY", fl, TEXTS, price=2.20, facts=FACTS, today=dt.date(2026, 12, 14))
    kinds = set(rep.by_type)
    assert {"offering", "atm", "warrants", "shelf", "cash", "deficiency"} <= kinds
    assert rep.by_type["offering"] >= 40                              # fresh and priced near market
    assert any("above its $1.50 minimum" in f.text for f in rep.findings)
    assert any("in the money" in f.text for f in rep.findings)
    assert any("baby shelf" in f.text for f in rep.findings)
    assert rep.score >= 70 and rep.shares_out == 12_000_000
    assert rep.next_earnings_est == "2027-02-09"
    low = score_dilution("TINY", fl, TEXTS, price=1.00, facts=None, today=dt.date(2026, 12, 14))
    assert "warrants" not in low.by_type                               # $2.00 warrants are out of the money at $1


def test_sec_client_needs_a_contact_and_filing_watch_alerts_new_filings():
    assert not EdgarClient("").enabled and not EdgarClient("TradingAssistant").enabled
    sub = json.loads(json.dumps(SUB))
    docs = {"company_tickers": {"0": {"cik_str": 1234, "ticker": "TINY", "title": "Tiny Bio"}}}

    def fetch(url):
        if "company_tickers" in url:
            return json.dumps(docs["company_tickers"]).encode()
        if "submissions" in url:
            return json.dumps(sub).encode()
        if "companyfacts" in url:
            return json.dumps(FACTS).encode()
        return b"<html>registered direct offering at a price of $2.10 per share</html>"
    alerts = []
    fw = FilingWatch(EdgarClient("TA test@example.com", per_second=1000, fetch=fetch),
                     alert=lambda lvl, s, t: alerts.append((lvl, s, t)))
    fw.poll(["TINY"], {"TINY": 2.2}, today=dt.date(2026, 12, 14))
    assert alerts == [] and fw.reports["TINY"].score > 0              # first look: baseline, no alert
    r = sub["filings"]["recent"]
    for k, v in (("accessionNumber", "0001-26-000006"), ("form", "424B5"), ("filingDate", "2026-12-14"),
                 ("acceptanceDateTime", "2026-12-14T08:00:00.000Z"), ("primaryDocument", "f.htm"), ("items", "")):
        r[k].insert(0, v)
    new = fw.poll(["TINY"], {"TINY": 2.2}, today=dt.date(2026, 12, 14))
    assert len(new) == 1 and new[0]["dilution"]
    assert alerts[0][0] == "warn" and "NEW FILING 424B5" in alerts[0][2]


# ---- macro -----------------------------------------------------------------------------------
def bar(t, o, h, l, c, v=1000):
    return NS(t=t, o=Dec(str(o)), h=Dec(str(h)), l=Dec(str(l)), c=Dec(str(c)), v=v)


def test_macro_inputs_and_direction_alert():
    bars = [bar(0, 5.0, 5.2, 4.9, 5.1), bar(60, 5.1, 5.15, 4.85, 4.95), bar(120, 4.95, 5.0, 4.7, 4.75)]
    sig = evaluate(bars, [], vwap=4.9, failed_test=False)
    reasons = [r for d, r in sig if d < 0]
    assert "lower highs and lower lows (1-min)" in reasons and "lost VWAP" in reasons
    m = Macro()
    text = m.on_bar("ABC", 180, bars, [], 4.9, False)
    assert text and text.startswith("direction change DOWN?")
    assert m.on_bar("ABC", 181, bars, [], 4.9, False) is None           # same candle: once


def test_macro_rally_on_falling_volume_and_delta_turn():
    bars = [bar(0, 1, 1.1, 1, 1.05, 3000), bar(60, 1.05, 1.15, 1.04, 1.1, 2000), bar(120, 1.1, 1.2, 1.09, 1.15, 1000)]
    assert (-1, "rally on falling volume") in evaluate(bars, [], None, False)
    fl = [NS(delta=100, v=1000)] * 5 + [NS(delta=-300, v=1000)] * 5
    assert (-1, "cumulative delta turned down over 5 min") in evaluate(bars[:1], fl, None, False)


# ---- scoring -----------------------------------------------------------------------------------
def test_label_day_outcomes():
    t = 1000
    bars = [(t, 1.0, 2.0, 1.0, 1.9, 1), (t + 100, 1.9, 2.2, 1.8, 1.9, 1), (t + 160, 1.9, 1.9, 1.0, 1.1, 1)]   # PM high 2.0; HOD 2.2 then 1.0
    lab = label_day(bars, prev_close=1.0, prev_high=1.2, pm_end=t + 50, reg_end=t + 1000)
    assert lab["fade_pm_50"] and not lab["fade_pm_60"]
    assert lab["cont_pm_10"] and not lab["cont_pm_25"]
    assert lab["fade_hod_50"] and lab["day_continuation"] and not lab["day_strong_continuation"]


def test_score_against_past_movers():
    past = []
    for i in range(40):
        dil = i * 2.5
        past.append(({"pct_up": 0.5 + ((i * 7) % 40) / 100, "dilution": dil, "catalyst": "x" if i % 2 else "y", "price": 2},
                     {"day_fade": dil > 50, "day_continuation": dil <= 50}))
    s = score({"pct_up": 0.9, "dilution": 90, "catalyst": "x", "price": 2}, past, k=10)
    assert s.n_past == 40 and s.k == 10 and not s.small_sample
    assert s.probabilities["day_fade"] >= 0.7 and 0.3 < s.base_rates["day_fade"] < 0.6
    assert s.percentiles["dilution"] > 90 and s.percentiles["shares_out"] == "missing"
    assert s.drivers and s.drivers[0][0] == "dilution"
    assert score({"pct_up": 0.9}, past[:5]).small_sample


def test_mover_history_round_trip_and_labelling(make_engine):
    e, b, *_ = make_engine()
    h = MoverHistory(":memory:")
    h.save_features("2026-12-11", "OLD", {"prev_close": 1.0, "prev_high": 1.1})
    intel = Intel(e.cfg, e, history=h)
    from engine.sessions import ET
    d = dt.date(2026, 12, 11)
    pm = dt.datetime.combine(d, dt.time(8, 0), ET).timestamp()
    rg = dt.datetime.combine(d, dt.time(10, 0), ET).timestamp()
    n = intel.label_past_days(lambda day, sym: [(pm, 1, 2, 1, 1.9, 1), (rg, 1.9, 2.0, 1.1, 1.2, 1)])
    assert n == 1 and h.labelled()[0][1]["day_continuation"]


def test_engine_snapshot_carries_intel(make_engine):
    e, b, *_ = make_engine()
    intel = Intel(e.cfg, e, history=MoverHistory(":memory:"))
    intel.catalyst["ABC"] = classify(["ABC FDA approval"])
    b.set_quote("ABC", "1.00", "1.01")
    b.print_trade("ABC", "1.00", 100)
    s = e.snapshot("ABC")
    assert s["intel"]["catalyst"] == "FDA and clinical results"
    assert s["intel"]["sec"].startswith("off") and s["intel"]["score"]["n"] == 0
    assert s["signals"]["side"] == "front" and "flow" in s["signals"]
