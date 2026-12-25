import pytest

from engine.journal import performance
from engine.sizing import r_lines
from engine.models import Side
from decimal import Decimal as D


def test_win_rate_counts_after_costs_and_breakeven():
    rows = [
        {"realized": "0.21", "net": "-0.49", "net_r": "-0.245"},   # up 21 cents, a loss after commission
        {"realized": "-1.80", "net": "-2.50", "net_r": "-1.25"},
        {"realized": "5.60", "net": "4.90", "net_r": "2.45"},
        {"realized": "4.00", "net": "3.30", "net_r": "1.65"},
    ]
    p = performance(rows)
    assert (p["wins"], p["losses"], p["win_rate"]) == (2, 2, 0.5)
    assert p["win_rate_before_costs"] == 0.75 and p["wins_before_costs"] == 3
    assert p["avg_win_r"] == pytest.approx(2.05) and p["avg_loss_r"] == pytest.approx(0.75, abs=0.005)
    assert p["breakeven_win_rate"] == pytest.approx(0.7475 / 2.7975, abs=1e-4)
    assert performance([])["win_rate"] is None


def test_r_lines_include_2_5r():
    lines = r_lines(Side.LONG, D("3.68"), D("3.40"))
    assert list(lines) == ["1R", "2R", "2.5R", "3R"] and lines["2.5R"] == D("4.38")


def test_short_locate_and_borrow_come_off_net(tmp_path):
    import datetime as dt

    from engine import journal as J
    from engine.sessions import ET

    class Clock:
        def to_et(self, ts):
            return dt.datetime.fromtimestamp(ts, ET)

    class Store:
        def __init__(self):
            import sqlite3
            self.db = sqlite3.connect(":memory:")
    st = Store()
    J.ensure(st)
    t = lambda d, h: dt.datetime(2026, 12, d, h, tzinfo=ET).timestamp()  # noqa: E731
    J.save_ticker_log(st, "2026-12-21", "SHRT", {"fee_rate": 100.0})
    rows = [{"trade_id": "a", "symbol": "SHRT", "side": "short", "shares": 7, "avg": "3.68", "r": "0.28",
             "realized": "0.50", "net": "0.20", "net_r": "0.1", "opened_ts": t(21, 10), "ts": t(22, 10)},
            {"trade_id": "b", "symbol": "SHRT", "side": "short", "shares": 7, "avg": "3.68", "r": "0.28",
             "realized": "0.50", "net": "0.20", "net_r": "0.1", "opened_ts": t(22, 11), "ts": t(22, 12)}]
    out = J.with_short_costs(st, Clock(), rows)
    assert out[0]["borrow"] == pytest.approx(27 * 1.0 / 360)          # ceil(7 x 3.68 x 1.02) = $27, one night
    assert out[1]["borrow"] == 0 and "unverified" in out[1]["borrow_basis"]
    J.set_note(st, "ticker", "2026-12-22:SHRT", "locate", "0.30")
    J.set_note(st, "ticker", "2026-12-22:SHRT", "borrow_actual", "0.10")
    out = J.with_short_costs(st, Clock(), rows)
    assert [j["locate"] for j in out] == [0.15, 0.15]
    assert sum(j["borrow"] for j in out) == pytest.approx(0.10) and out[0]["borrow_basis"] == "IBKR actual"
    assert float(out[0]["net"]) == pytest.approx(0.20 - 0.15 - 0.10)
    assert float(out[0]["net_r"]) == pytest.approx((0.20 - 0.25) / (0.28 * 7), abs=1e-4)
    assert J.performance(out)["wins"] == 1                              # trade a became a loss after costs
