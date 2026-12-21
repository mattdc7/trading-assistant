"""SPEC §15 acceptance tests 2-5, 12-14, 21 (Risk Engine, counters, sizing balance)."""
import datetime as dt
from decimal import Decimal as Dec

import pytest

from engine.models import Rejection
from engine.risk.core import Limits, RiskEngine, RiskStore, sizing_balance

DAY = dt.date(2026, 12, 14)


def eng(cfg, tmp_path, name="r.sqlite", virtual=False):
    # These tests cover sizing from the broker's balance; virtual-balance tests pass virtual=True.
    c = cfg.with_overrides({"account": {"virtual": virtual}})
    return RiskEngine(c, RiskStore(tmp_path / name))


def test_virtual_balance_ignores_broker_and_moves_with_results(cfg, tmp_path):
    r = eng(cfg, tmp_path, virtual=True)
    r.start_day(DAY, Dec("250000"))                          # the paper account's real balance is ignored
    assert r.limits.sizing_balance == Dec("2000") and r.limits.normal_risk == Dec("2.00")
    r.record_closed_trade("ABC", Dec("12.50"), DAY)          # a win adds
    r.record_costs("ABC", commissions=Dec("2.00"))           # commissions come off
    r.record_closed_trade("ABC", Dec("-3.00"), DAY)
    st = r.status()
    assert Dec(st["virtual_balance"]) == Dec("2007.50") and Dec(st["day_net"]) == Dec("7.50")
    assert r.daily_loss() == Dec("3.00")                      # loss counter: losses only (SPEC §3)
    r2 = eng(cfg, tmp_path, virtual=True)                    # persisted
    assert Dec(r2.status()["virtual_balance"]) == Dec("2007.50")
    r2.start_day(DAY + dt.timedelta(days=1), Dec("250000"))
    assert r2.limits.sizing_balance == Dec("2000")             # under $3,000: stays at $2,000 (SPEC §3)
    assert Dec(r2.status()["virtual_balance"]) == Dec("2007.50")   # a new day never resets the account to $2,000
    r2.record_closed_trade("ABC", Dec("1100"), DAY + dt.timedelta(days=1))
    r2.start_day(DAY + dt.timedelta(days=2), Dec("250000"))
    assert r2.limits.sizing_balance == Dec("3107.50")


# ---- 13 / 14 / 21: sizing balance -------------------------------------------------
@pytest.mark.parametrize("bal,normal,daily", [("1800", "1.80", "45.00"), ("2600", "2.00", "50.00"),
                                              ("3100", "3.10", "77.50")])
def test_13_sizing_balance_before_3000(cfg, bal, normal, daily):
    sb, _ = sizing_balance(Dec(bal), False, cfg)
    lim = Limits.from_balance(sb, cfg)
    assert lim.normal_risk == Dec(normal)
    assert lim.daily_max_loss == Dec(daily)


@pytest.mark.parametrize("bal,expected", [("2999", "2750"), ("2600", "2500"), ("2300", "2250"),
                                          ("2100", "2000"), ("1900", "1900")])
def test_14_sizing_balance_after_3000(cfg, bal, expected):
    sb, reached = sizing_balance(Dec(bal), True, cfg)
    assert sb == Dec(expected) and reached


def test_21_recovery_steps_back_up(cfg, tmp_path):
    r = eng(cfg, tmp_path)
    r.start_day(DAY, Dec("3200"))                       # reaches $3,000
    r.start_day(DAY + dt.timedelta(days=1), Dec("2600"))
    assert r.limits.sizing_balance == Dec("2500")
    r.start_day(DAY + dt.timedelta(days=2), Dec("2800"))
    assert r.limits.sizing_balance == Dec("2750")


def test_sizing_balance_set_once_per_day(cfg, tmp_path):
    r = eng(cfg, tmp_path)
    r.start_day(DAY, Dec("1800"))
    r.start_day(DAY, Dec("2600"))                       # mid-session call is ignored
    assert r.limits.sizing_balance == Dec("1800")


def test_limits_table_at_2000_and_4000(cfg):
    a = Limits.from_balance(Dec("2000"), cfg)
    b = Limits.from_balance(Dec("4000"), cfg)
    assert (a.daily_max_loss, a.ticker_max_loss, a.normal_risk, a.big_risk, a.kill) == \
        (Dec("50"), Dec("10"), Dec("2"), Dec("4"), Dec("5"))
    assert (b.daily_max_loss, b.ticker_max_loss, b.normal_risk, b.big_risk, b.kill) == \
        (Dec("100"), Dec("20"), Dec("4"), Dec("8"), Dec("10"))


# ---- 3 / 4 / 5: loss counters --------------------------------------------------------
def test_03_wins_never_offset_losses(cfg, tmp_path):
    r = eng(cfg, tmp_path)
    r.start_day(DAY, Dec("2000"))
    for x in (-2, -2, 6, -2, -2):
        r.record_closed_trade("ABC", Dec(x), DAY)
        assert not r.is_locked("ABC")
    r.record_closed_trade("ABC", Dec(-2), DAY)
    assert r.ticker_loss("ABC") == Dec("10")
    assert r.is_locked("ABC")
    assert not r.is_locked("XYZ")
    assert isinstance(r.check_entry("ABC", Dec("0.28"), False, DAY), Rejection)


def test_04_net_positive_trade_adds_nothing(cfg, tmp_path):
    r = eng(cfg, tmp_path)
    r.start_day(DAY, Dec("2000"))
    net = 4 * Dec("0.30") + 3 * Dec("-0.28")
    assert net == Dec("0.36")
    r.record_closed_trade("ABC", net, DAY)
    assert r.ticker_loss("ABC") == 0 and r.daily_loss() == 0


def test_05_daily_lockout_at_50_survives_restart(cfg, tmp_path):
    r = eng(cfg, tmp_path)
    r.start_day(DAY, Dec("2000"))
    syms = [f"T{i}" for i in range(6)]
    for s in syms[:5]:
        r.record_closed_trade(s, Dec("-9.99"), DAY)
    assert not r.is_locked()                            # 49.95
    r.record_closed_trade(syms[5], Dec("-0.05"), DAY)   # 50.00
    assert r.is_locked()
    r2 = eng(cfg, tmp_path)                              # restart: same db
    assert r2.is_locked() and r2.daily_loss() == Dec("50.00")
    assert isinstance(r2.check_entry("NEW", Dec("0.10"), False, DAY), Rejection)
    r2.start_day(DAY + dt.timedelta(days=1), Dec("2000"))  # midnight ET reset
    assert not r2.is_locked()


def test_corrupt_state_fails_closed(cfg, tmp_path):
    r = eng(cfg, tmp_path)
    r.start_day(DAY, Dec("2000"))
    r.store.db.execute("UPDATE risk_state SET body = '{\"bogus\": 1}'")
    r2 = eng(cfg, tmp_path)
    assert not r2.healthy
    assert isinstance(r2.check_entry("ABC", Dec("0.28"), False, DAY), Rejection)


# ---- 2: budget downsizing ------------------------------------------------------------
def test_02_downsized_then_rejected(cfg, tmp_path):
    r = eng(cfg, tmp_path)
    r.start_day(DAY, Dec("2000"))
    r.record_closed_trade("ABC", Dec("-9.00"), DAY)    # $1 left on ABC
    shares, reduced, risk = r.check_entry("ABC", Dec("0.28"), False, DAY)
    assert (shares, reduced) == (3, True) and risk == Dec("0.84")
    r.set_open_risk("ABC", Dec("0.90"))                  # an open position eats the rest
    res = r.check_entry("ABC", Dec("0.28"), False, DAY)
    assert isinstance(res, Rejection) and "1 share" in res.reason


def test_daily_budget_includes_open_risk_everywhere(cfg, tmp_path):
    r = eng(cfg, tmp_path)
    r.start_day(DAY, Dec("2000"))
    for i in range(5):
        r.record_closed_trade(f"L{i}", Dec("-9.80"), DAY)  # 49.00 used, $1 left today
    r.set_open_risk("OTHER", Dec("0.50"))
    shares, reduced, _ = r.check_entry("NEW", Dec("0.10"), False, DAY)
    assert shares == 5 and reduced


def test_12_kill_amount(cfg):
    assert Limits.from_balance(Dec("2000"), cfg).kill == Dec("5.00")
