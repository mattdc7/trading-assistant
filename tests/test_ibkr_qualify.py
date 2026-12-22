"""ib_async 3.x refuses market data, depth and history for a contract without a conId (the 12-16 and
12-21 paper crashes). The adapter must look each ticker up first, and survive one IBKR doesn't know."""
import asyncio

from ib_async import Stock

from engine.broker.ibkr import IBKRPaperAdapter
from engine.config import load_config


class StubIB:
    def __init__(self, known):
        self.known, self.calls = known, []

    @staticmethod
    def _check(c):
        if not c.conId:
            raise ValueError(f"Contract {c!r} can't be hashed because no 'conId' value exists.")

    async def qualifyContractsAsync(self, *cs):
        self.calls.append(("qualify", cs[0].symbol))
        return [Stock(conId=self.known[c.symbol], symbol=c.symbol, exchange="SMART", currency="USD",
                      primaryExchange="NASDAQ") if c.symbol in self.known else None for c in cs]

    def reqMktData(self, c, genericTickList=""):
        self._check(c); self.calls.append(("mkt", c.symbol)); return object()

    def reqTickByTickData(self, c, kind):
        self._check(c); self.calls.append(("tbt", c.symbol))

    def reqMktDepth(self, c, numRows=10, isSmartDepth=False):
        self._check(c); self.calls.append(("depth", c.symbol, numRows)); return None

    async def reqHistoricalDataAsync(self, c, **kw):
        self._check(c); self.calls.append(("hist", c.symbol)); return []


def make(known):
    a = IBKRPaperAdapter(load_config())
    a.ib = StubIB(known)
    return a


def test_subscribe_depth_and_history_use_qualified_contract():
    async def run():
        a = make({"NVDA": 4815747})
        a.subscribe("NVDA", tick_by_tick=True)          # used to raise ValueError here
        a.subscribe_depth("NVDA")
        await asyncio.sleep(0.01)
        assert await a.daily_history("NVDA") == []
        calls = a.ib.calls
        assert ("mkt", "NVDA") in calls and ("tbt", "NVDA") in calls and ("hist", "NVDA") in calls
        assert any(c[0] == "depth" for c in calls)
        assert sum(1 for c in calls if c[0] == "qualify") == 1     # looked up once, then cached
        assert a.contract("NVDA").conId == 4815747
    asyncio.run(run())


def test_unknown_ticker_does_not_crash():
    async def run():
        a = make({})
        a.subscribe("ZZZZ")
        a.subscribe_depth("ZZZZ")
        await asyncio.sleep(0.01)
        assert await a.intraday_history("ZZZZ") == []
        assert not any(c[0] in ("mkt", "depth", "hist") for c in a.ib.calls)
        assert a.depth("ZZZZ") is None
    asyncio.run(run())
