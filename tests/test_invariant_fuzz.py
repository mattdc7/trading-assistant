"""Order Safety Invariant under random interleavings (SPEC §6.1, test 9 generalised).

Random trader actions, random price paths and random broker timing (requests processed and answers
delivered in random chunks). After every broker step the broker's own state must satisfy:
  - the position never crosses zero (no accidental short from a long, or long from a short)
  - live exit-side quantity never exceeds the position
"""
import random
from decimal import Decimal as Dec

import pytest

from engine.models import Action, Side
from engine.broker.sim import SimBroker


def broker_invariant(b: SimBroker, sym: str, side: Side):
    pos = b.positions().get(sym)
    qty = pos.qty if pos else 0
    assert side.sign * qty >= 0, f"position crossed zero: {qty}"
    exit_action = side.exit_action
    live_exit = sum(o.remaining for o in b.open_orders()
                    if o.spec.symbol == sym and o.spec.action is exit_action and not o.spec.ref.split(":")[1] == "entry")
    assert live_exit <= abs(qty), f"over-coverage: {live_exit} exit vs {qty} held"


@pytest.mark.parametrize("seed", range(300))
def test_fuzz_invariant(make_engine, cfg, seed):
    rnd = random.Random(seed)
    cfg["stops"]["exit_method"] = rnd.choice(["A", "B"])
    cfg["guard"]["confirm_s"] = 10**9    # sim positions lead undelivered events; the guard has its own tests
    side = rnd.choice([Side.LONG, Side.SHORT])
    e, b, r, c = make_engine(auto=False)
    b.shortable["ABC"] = 1_000_000
    b.trigger_count = rnd.choice([1, 2])
    b.max_fill_per_quote = rnd.choice([None, 1, 3])
    px = Dec("4.00")
    b.set_quote("ABC", px, px + Dec("0.01"))
    b.run()
    level = px - Dec("0.30") if side is Side.LONG else px + Dec("0.31")
    e.set_level("ABC", level)
    e.enter("ABC", side, big=rnd.random() < 0.5)
    for step in range(200):
        a = rnd.random()
        if a < 0.30:
            px = max(Dec("0.50"), px + Dec(rnd.choice([-12, -6, -3, -1, 0, 1, 3, 6, 12])) / 100)
            b.set_quote("ABC", px, px + Dec(rnd.choice([0, 1, 2])) / 100)
        elif a < 0.40:
            e.partial_exit("ABC", rnd.choice([Dec("0.5"), Dec("0.25")]))
        elif a < 0.45:
            e.full_exit("ABC")
        elif a < 0.52:
            e.stop_to("ABC", rnd.choice(["BE", "1R", "slide"]))
        elif a < 0.54:
            e.panic("ABC")
        elif a < 0.60:                                   # new entry, or an add to the open position
            lv = px - Dec("0.30") if side is Side.LONG else px + Dec("0.31")
            e.set_level("ABC", lv)
            e.enter("ABC", side)
        elif a < 0.80:
            b.process(rnd.randint(1, 2))
        else:
            b.deliver(rnd.randint(1, 3))
        broker_invariant(b, "ABC", side)
    # settle: the market sweeps through any stop, everything must end flat and consistent
    e.full_exit("ABC")
    for _ in range(30):
        b.run()
        far = px - Dec("2") if side is Side.LONG else px + Dec("2")
        b.set_quote("ABC", max(Dec("0.01"), far), max(Dec("0.01"), far) + Dec("0.01"))
        broker_invariant(b, "ABC", side)
    b.run()
    assert b.positions().get("ABC") is None
    assert "ABC" not in e.trades
    bad = [a.text for a in e.alerts if a.level == "critical" and "KILL" not in a.text]
    assert not bad, bad
