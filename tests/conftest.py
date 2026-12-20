import datetime as dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine.app import Engine, EngineStore           # noqa: E402
from engine.broker.sim import SimBroker              # noqa: E402
from engine.config import load_config                 # noqa: E402
from engine.risk.core import RiskEngine, RiskStore    # noqa: E402
from engine.risk.service import LocalRiskClient       # noqa: E402
from engine.sessions import ET                        # noqa: E402


def et_ts(h, m=0, s=0, day=dt.date(2026, 12, 14)):
    return dt.datetime(day.year, day.month, day.day, h, m, s, tzinfo=ET).timestamp()


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def cfg():
    # The front-side short gate (SPEC §5.3) has its own tests; elsewhere shorts are tested without it.
    return load_config(overrides={"guard": {"confirm_checks": 1, "confirm_s": 0}, "gates": {"front_side_short": "off"}})


@pytest.fixture
def make_engine(cfg, tmp_path):
    """Build (engine, broker, risk_engine, clock). Pass the same tmp db names to simulate a restart."""
    def _make(broker=None, clock=None, net_liq="2000", risk_db="risk.sqlite", eng_db="engine.sqlite",
              auto=True, start=True):
        clock = clock or Clock(et_ts(10, 0))
        broker = broker or SimBroker(cfg, auto=auto, net_liq=net_liq)
        risk = RiskEngine(cfg, RiskStore(tmp_path / risk_db))
        eng = Engine(cfg, broker, LocalRiskClient(risk), EngineStore(tmp_path / eng_db), now=clock)
        if start:
            eng.start_day()
            eng.reconcile()
        return eng, broker, risk, clock
    return _make
