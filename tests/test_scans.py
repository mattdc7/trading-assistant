import asyncio
import datetime as dt

import pytest

from engine.scans import ScanBook, ScanRunner, clean, evaluate
from engine.sessions import ET


class Clock:
    def to_et(self, ts):
        return dt.datetime.fromtimestamp(ts, ET)


def ts(h, m=0):
    return dt.datetime(2026, 12, 21, h, m, tzinfo=ET).timestamp()


FADER = {"symbol": "FADE", "prev_close": 2.0, "open": 2.2, "high": 2.9, "last": 2.1, "volume": 5e6}   # +45% at high, +5% now
RUNNER = {"symbol": "RUN", "prev_close": 1.0, "open": 1.1, "high": 1.6, "last": 1.5, "volume": 9e6}   # open->close +36%


def test_day_high_finds_a_stock_that_faded():
    s = {"kind": "day_high", "min_pct": 0.30}
    assert evaluate(s, FADER)["metric"] == pytest.approx(0.45)
    assert evaluate({"kind": "now", "min_pct": 0.30}, FADER) is None


def test_open_close_and_filters():
    s = {"kind": "open_close", "min_pct": 0.20}
    assert evaluate(s, RUNNER)["metric"] == pytest.approx(1.5 / 1.1 - 1)
    assert evaluate({**s, "max_price": 1.0}, RUNNER) is None
    assert evaluate({**s, "min_dollar_volume": 2e7}, RUNNER) is None
    assert evaluate({**s, "min_volume": 1e6}, RUNNER) is not None
    assert evaluate(s, {**RUNNER, "close_rth": 1.2}) is None          # closed only +9% from the open


def test_clean_validates():
    with pytest.raises(ValueError):
        clean({"name": "", "kind": "now"}, set())
    with pytest.raises(ValueError):
        clean({"name": "x", "kind": "nope"}, set())
    with pytest.raises(ValueError):
        clean({"name": "x", "kind": "now", "min_pct": 30}, set())     # 30 means 3000%: must be 0.30
    assert clean({"name": "Gap ups", "kind": "now"}, {"gap_ups"})["id"] == "gap_ups_2"


def test_book_save_delete_and_results_by_day(tmp_path):
    b = ScanBook(tmp_path / "scans.json", tmp_path / "scans.sqlite")
    assert [d["id"] for d in b.defs] == ["intraday", "nextday"]
    s = b.save({"name": "Up 50% open to close", "kind": "open_close", "min_pct": 0.5})
    assert ScanBook(tmp_path / "scans.json", tmp_path / "s2.sqlite").get(s["id"])["min_pct"] == 0.5   # kept on disk
    with pytest.raises(ValueError):
        b.delete("intraday")                                           # the live scan can be edited, not deleted
    b.delete(s["id"])
    b.record("2026-12-21", "nextday", [{"symbol": "A", "metric": 0.2}, {"symbol": "B", "metric": 0.4}], 1.0, 9, None)
    b.record("2026-12-22", "nextday", [], 2.0, 3, None)
    assert [r["symbol"] for r in b.results("2026-12-21", "nextday")["rows"]] == ["B", "A"]
    assert b.days("nextday") == ["2026-12-22", "2026-12-21"]


class Source:
    def __init__(self, rows):
        self.rows = {r["symbol"]: r for r in rows}

    async def candidates(self, scan):
        return ["RUN"]                                   # FADE fell off the live lists ...

    async def quotes(self, syms):
        return [self.rows[s] for s in syms if s in self.rows]

    async def rth_close(self, sym):
        return 1.45


def test_runner_after_hours_includes_recorded_movers_and_uses_4pm_close(tmp_path):
    b = ScanBook(tmp_path / "scans.json", tmp_path / "scans.sqlite")
    movers = {"mover_pct": 0.30, "watch_pct": 0.15}
    r = ScanRunner(b, Source([FADER, RUNNER]), Clock(), lambda: ts(18, 30), recorded=lambda day: ["FADE"],
                   cfg_movers=movers)
    asyncio.run(r.run())
    day = r.day()
    assert {x["symbol"] for x in b.results(day, "intraday")["rows"]} == {"FADE", "RUN"}   # ... but was recorded
    nd = b.results(day, "nextday")["rows"]
    assert [x["symbol"] for x in nd] == ["RUN"] and nd[0]["metric"] == pytest.approx(1.45 / 1.1 - 1)
    b.save({"id": "intraday", "min_pct": 0.40})
    r.apply_live()
    assert movers["mover_pct"] == 0.40                   # editing the live scan moves the mover alert threshold


def test_changing_only_the_percent_updates_the_name(tmp_path):
    b = ScanBook(tmp_path / "scans.json", tmp_path / "scans.sqlite")
    assert b.save({"id": "nextday", "min_pct": 0.35})["name"] == "Next-day prep: closed up 35%+ from today's open"
    assert b.save({"id": "nextday", "name": "Mine", "min_pct": 0.4})["name"] == "Mine"


def test_day_row_from_ibkr_bars_after_hours():
    from types import SimpleNamespace as B

    from engine.broker.ibkr import day_row
    utc = dt.timezone.utc
    daily = [B(date=dt.date(2026, 12, 18), open=1.9, high=2.1, low=1.8, close=2.0, volume=1e6),
             B(date=dt.date(2026, 12, 21), open=2.2, high=2.6, low=2.1, close=2.4, volume=9e6)]
    ext = [B(date=dt.datetime(2026, 12, 21, 9, 0, tzinfo=utc), open=2.1, high=2.9, low=2.1, close=2.8, volume=1e5),   # 4:00 ET pre-market spike
           B(date=dt.datetime(2026, 12, 21, 23, 45, tzinfo=utc), open=2.3, high=2.35, low=2.2, close=2.25, volume=5e4)]
    r = day_row("FADE", daily, ext)
    assert r["prev_close"] == 2.0 and r["open"] == 2.2 and r["high"] == 2.9 and r["close_rth"] == 2.4 and r["last"] == 2.25
    assert evaluate({"kind": "day_high", "min_pct": 0.30}, r)["metric"] == pytest.approx(0.45)
    assert evaluate({"kind": "open_close", "min_pct": 0.05}, r)["metric"] == pytest.approx(2.4 / 2.2 - 1)


def test_no_prices_is_reported_not_called_nothing_met(tmp_path):
    class Blank(Source):
        async def quotes(self, syms):
            return [{"symbol": s, "prev_close": None, "open": None, "high": None, "last": None, "volume": None} for s in syms]
    b = ScanBook(tmp_path / "scans.json", tmp_path / "scans.sqlite")
    r = ScanRunner(b, Blank([]), Clock(), lambda: ts(18, 30))
    asyncio.run(r.run("intraday"))
    res = b.results(r.day(), "intraday")
    assert res["rows"] == [] and "no market data subscription" in res["error"]


def test_delayed_rows_are_labelled(tmp_path):
    b = ScanBook(tmp_path / "scans.json", tmp_path / "scans.sqlite")
    r = ScanRunner(b, Source([{**RUNNER, "delayed": True}]), Clock(), lambda: ts(12, 0))
    asyncio.run(r.run("intraday"))
    res = b.results(r.day(), "intraday")
    assert res["rows"][0]["delayed"] and "delayed" in res["error"]
