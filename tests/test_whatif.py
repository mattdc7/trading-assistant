import sqlite3

import pytest

from engine.whatif import SCHEMA, replay, summary

T0 = 1_800_000_000 - (1_800_000_000 % 60)


def bars(closes, start=T0 - 600):
    """1-min bars with high/low 2 cents around the close."""
    return [(start + 60 * i, c, c + 0.02, c - 0.02, c) for i, c in enumerate(closes)]


# long from 5.00 at T0, stop 4.80 (R = 0.20), out at 5.20 (+1R) at T0+5min
TRADE = {"side": "long", "avg": "5.00", "risk_level": "4.80", "exit_avg": "5.20", "opened_ts": T0, "ts": T0 + 300,
         "symbol": "X", "r": "0.20", "shares": 10, "realized": "2.00", "net": "1.30", "net_r": "0.65", "mfe_r": "3.2",
         "marked_r": "2.5", "trade_id": "t1"}
PATH = bars([4.95, 4.96, 4.97, 4.98, 4.99, 4.98, 4.97, 4.98, 4.99, 5.00,        # 10 minutes before entry
             5.00, 5.05, 5.10, 5.15, 5.18, 5.20, 5.30, 5.40, 5.50, 5.60, 5.64, 5.50, 5.40] + [5.40] * 60)


def test_fixed_targets_and_timing():
    sc = replay(TRADE, PATH)
    assert sc["exit at 1R"] == 1.0 and sc["exit at 2R"] == 2.0 and sc["exit at 2.5R"] == 2.5 and sc["exit at 3R"] == 3.0
    assert sc["exit 2 min later"] == pytest.approx((5.40 - 5.00) / 0.20)
    assert sc["exit 2 min sooner"] == pytest.approx((5.15 - 5.00) / 0.20)
    assert sc["exit 15 min sooner"] is None                      # before the entry
    # entering a minute later at 5.05: stop 4.80 -> R = 0.25, out at 5.20
    assert sc["enter 1 min later"] == pytest.approx((5.20 - 5.05) / 0.25)
    assert sc["enter 1 min sooner"] == pytest.approx((5.20 - 5.00) / (5.00 - 4.80))


def test_later_exit_respects_the_stop():
    path = bars([5.0] * 10 + [5.0, 5.05, 5.1, 5.15, 5.18, 5.20, 4.70, 4.60] + [4.6] * 60)
    sc = replay(TRADE, path)
    assert sc["exit 2 min later"] == -1.0 and sc["exit at 2R"] == -1.0


def test_summary_marked_vs_actual_and_costs():
    db = sqlite3.connect(":memory:")
    db.execute(SCHEMA)
    db.executemany("INSERT INTO trade_bars VALUES ('X',?,?,?,?,?)", PATH)
    s = summary([TRADE], db, min_trades=20)
    assert s["trades"] == 1 and not s["enough"]
    assert s["marked"]["avg_marked_r"] == 2.5 and s["marked"]["avg_actual_r"] == 0.65 and s["marked"]["reached"] == 1
    cost_r = (2.00 - 1.30) / 2.0                                  # 0.35R of costs come off every scenario
    at2 = next(x for x in s["scenarios"] if x["name"] == "exit at 2R")
    assert at2["avg_r"] == pytest.approx(2.0 - cost_r) and at2["d_avg_r"] == pytest.approx(2.0 - cost_r - 0.65)


def test_gave_back_and_left_early():
    db = sqlite3.connect(":memory:")
    db.execute(SCHEMA)
    db.executemany("INSERT INTO trade_bars VALUES ('X',?,?,?,?,?)", PATH)
    t = summary([TRADE], db)["per_trade"][0]
    # out at +1R gross; before the exit the best high was 5.20 (+1R); in the hour after, 5.66 (+3.3R)
    assert t["gave_back_r"] == pytest.approx(0.0, abs=1e-6) and t["left_r"] == pytest.approx(2.3, abs=1e-6)
