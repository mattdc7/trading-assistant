"""IBKR adapter over ib_async, PAPER ONLY (SPEC §0.2, §13).

Safety:
- Refuses to run unless every managed account id starts with a paper prefix (DU..., DF...). There is no
  setting that allows a live account: going live is a deliberate code change after the §15 go-live gate.
- Every order carries an orderRef tag ("ta:<role>:<trade>:<side>:<level>") so a restart can re-adopt it.

Items marked [VERIFY] are untested assumptions about IBKR behaviour; the scripts in verification/ test
them on the paper account and record results in docs/verification.md.

This adapter has NOT been run against IB Gateway from the build environment (no gateway there).
Run `python -m verification.v00_connect` first.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
from decimal import Decimal

from ib_async import IB, LimitOrder, ScannerSubscription, Stock, StopLimitOrder
from ib_async import Order as IBOrder

from ..sessions import ET
from ..models import ZERO, Action, BrokerOrder, D, Fill, OrderSpec, OrderStatus, OrderType, Quote, TIF
from .base import (AccountSnapshot, BrokerAdapter, BrokerPosition, CommissionEvent, ConnectionEvent, FillEvent, OrderError,
                   OrderUpdate, QuoteEvent, TradeEvent, HaltEvent)

log = logging.getLogger(__name__)



class NotPaperAccount(RuntimeError):
    pass


# ------------------------------------------------------------------ pure mapping helpers (unit-tested)
def check_paper_accounts(accounts: list[str], prefixes) -> None:
    if not accounts:
        raise NotPaperAccount("IBKR reported no managed accounts")
    bad = [a for a in accounts if not any(a.startswith(p) for p in prefixes)]
    if bad:
        raise NotPaperAccount(f"refusing to trade: non-paper account(s) {bad}. This build is paper-only.")


def to_ib_order(spec: OrderSpec, trigger_method: int) -> IBOrder:
    if spec.order_type is OrderType.STP_LMT:
        o = StopLimitOrder(spec.action.value, spec.qty, float(spec.limit), float(spec.stop))
        o.triggerMethod = trigger_method                 # 1 = double bid/ask [VERIFY in extended hours]
    else:
        o = LimitOrder(spec.action.value, spec.qty, float(spec.limit))
    o.tif = spec.tif.value
    o.outsideRth = spec.outside_rth
    o.orderRef = spec.ref
    return o


def apply_spec(o: IBOrder, spec: OrderSpec, trigger_method: int) -> IBOrder:
    """Modify in place (IBKR modifies by re-sending the same orderId)."""
    o.totalQuantity = spec.qty
    o.lmtPrice = float(spec.limit)
    if spec.order_type is OrderType.STP_LMT:
        o.orderType = "STP LMT"
        o.auxPrice = float(spec.stop)
        o.triggerMethod = trigger_method
    else:
        o.orderType = "LMT"                              # fallback B: stop-limit -> plain limit [VERIFY allowed]
        o.auxPrice = 0.0
    return o


def map_status(ib_status: str, order_type: str, submitted_means_triggered: bool) -> OrderStatus:
    if ib_status in ("PendingSubmit", "ApiPending"):
        return OrderStatus.PENDING_SUBMIT
    if ib_status == "PreSubmitted":
        return OrderStatus.WORKING
    if ib_status == "Submitted":
        # [VERIFY] For IBKR-simulated stop-limits (always the case on paper), the order sits in PreSubmitted
        # until it triggers, then becomes Submitted. Exchange-native stops are Submitted while untriggered.
        if order_type == "STP LMT" and submitted_means_triggered:
            return OrderStatus.TRIGGERED
        return OrderStatus.WORKING
    if ib_status == "Filled":
        return OrderStatus.FILLED
    if ib_status in ("Cancelled", "ApiCancelled", "PendingCancel"):
        return OrderStatus.CANCELLED if ib_status != "PendingCancel" else OrderStatus.WORKING
    if ib_status == "Inactive":
        return OrderStatus.REJECTED
    return OrderStatus.WORKING


def spec_from_ib(symbol: str, o: IBOrder) -> OrderSpec:
    ot = OrderType.STP_LMT if o.orderType == "STP LMT" else OrderType.LMT
    return OrderSpec(symbol, Action(o.action), int(o.totalQuantity), ot, D(o.lmtPrice),
                     stop=D(o.auxPrice) if ot is OrderType.STP_LMT else None,
                     tif=TIF(o.tif) if o.tif in ("IOC", "DAY", "GTC") else TIF.DAY,
                     outside_rth=bool(o.outsideRth), ref=o.orderRef or "")


# market data refused: 354 not subscribed, 10089/10090 needs subscription, 10167/10168 delayed only, 162 history
DATA_ERRORS = {354, 10089, 10090, 10167, 10168, 162}


def day_row(symbol: str, daily: list, ext: list) -> dict | None:
    """One ticker's day from IBKR bars: daily (regular hours, date-stamped) and today's 15-min bars with
    extended hours (UTC datetimes). "Today" is the ET date of the latest extended-hours bar."""
    if not ext and not daily:
        return None
    def et_day(b):
        d = b.date
        if isinstance(d, dt.datetime):
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            return d.astimezone(ET).date()
        return d if isinstance(d, dt.date) else dt.date.fromisoformat(str(d)[:10])
    today = et_day(ext[-1]) if ext else et_day(daily[-1])
    tb = [b for b in ext if et_day(b) == today]
    d_today = next((b for b in daily if et_day(b) == today), None)
    before = [b for b in daily if et_day(b) < today]
    prev_close = float(before[-1].close) if before else None
    highs = [float(b.high) for b in tb] + ([float(d_today.high)] if d_today else [])
    last = float(tb[-1].close) if tb else (float(d_today.close) if d_today else None)
    vol = float(d_today.volume) if d_today and d_today.volume else (sum(float(b.volume or 0) for b in tb) or None)
    return {"symbol": symbol, "prev_close": prev_close, "open": float(d_today.open) if d_today else None,
            "high": max(highs) if highs else None, "last": last, "volume": vol,
            "close_rth": float(d_today.close) if d_today else None}


# ------------------------------------------------------------------ adapter
class IBKRPaperAdapter(BrokerAdapter):
    def __init__(self, cfg):
        self.cfg = cfg
        k = cfg.broker.ibkr
        self.host, self.port, self.client_id = k.host, int(k.port), int(k.client_id)
        self.prefixes = list(k.paper_account_prefixes)
        self.trigger_method = int(k.stop_trigger_method)
        self.submitted_means_triggered = bool(k.get("submitted_means_triggered", True))
        self.ib = IB()
        self._listener = None
        self._trades: dict[int, object] = {}             # orderId -> ib_async Trade
        self._last_request: dict[int, str] = {}
        self._halted: dict = {}
        self._depth: dict[str, object] = {}
        self._tickers: dict[str, object] = {}
        self._contracts: dict[str, Stock] = {}           # qualified only (they carry IBKR's conId)
        self._waiting: dict[str, list] = {}              # requests held until the ticker is qualified
        self._unknown: set[str] = set()                  # tickers IBKR could not identify
        self.data_problems: dict[str, str] = {}          # ticker -> IBKR market data error (no subscription etc.)
        self._account = ""
        self._seen_exec: set[str] = set()
        self._tbt: set[str] = set()
        self._last_trade_key: dict[str, tuple] = {}

    # ---------------------------------------------------------- connection
    async def connect(self) -> None:
        await self.ib.connectAsync(self.host, self.port, clientId=self.client_id, timeout=10)
        accounts = self.ib.managedAccounts()
        try:
            check_paper_accounts(accounts, self.prefixes)
        except NotPaperAccount:
            self.ib.disconnect()
            raise
        self._account = accounts[0]
        ib = self.ib
        ib.orderStatusEvent += self._on_order_status
        ib.openOrderEvent += self._on_order_status
        ib.execDetailsEvent += self._on_exec
        ib.commissionReportEvent += self._on_commission
        ib.errorEvent += self._on_error
        ib.disconnectedEvent += lambda: self._emit(ConnectionEvent(False))
        ib.pendingTickersEvent += self._on_tickers
        for t in ib.openTrades():
            self._trades[t.order.orderId] = t
            self._remember(t.contract)
        for p in ib.positions():
            self._remember(p.contract)

    async def clock_skew_s(self) -> float:
        """SPEC §14: block trading if the PC clock is more than 1 s off (IBKR server time as reference)."""
        import time
        t0 = time.time()
        server = await self.ib.reqCurrentTimeAsync()
        t1 = time.time()
        return abs(server.timestamp() - (t0 + t1) / 2)

    def set_listener(self, fn) -> None:
        self._listener = fn

    def _emit(self, ev) -> None:
        if self._listener:
            try:
                self._listener(ev)
            except Exception:                            # never let an engine bug kill the IB event loop
                log.exception("engine listener failed on %r", ev)

    @property
    def connected(self) -> bool:
        return self.ib.isConnected()

    # ---------------------------------------------------------- market data
    def _remember(self, c) -> None:
        if c is not None and getattr(c, "conId", 0) and getattr(c, "secType", "STK") == "STK":
            # a copy routed via SMART, whatever exchange IBKR reported (positions show the listing exchange)
            self._contracts.setdefault(c.symbol, Stock(conId=c.conId, symbol=c.symbol, exchange="SMART",
                                                       currency=c.currency or "USD",
                                                       primaryExchange=getattr(c, "primaryExchange", "") or ""))

    def contract(self, symbol: str) -> Stock:
        """The qualified contract when known. ib_async 3.x refuses market data, depth and history for a
        contract without a conId, so requests go through qualify()/_when_ready() first."""
        return self._contracts.get(symbol) or Stock(symbol, "SMART", "USD")

    async def qualify(self, symbol: str):
        """Look the ticker up with IBKR once and cache it; None if IBKR doesn't know it."""
        if symbol in self._contracts:
            return self._contracts[symbol]
        try:
            res = await self.ib.qualifyContractsAsync(Stock(symbol, "SMART", "USD"))
        except Exception:  # noqa: BLE001 - an unknown ticker must not stop the app
            log.exception("contract lookup failed for %s", symbol)
            res = []
        c = next((x for x in res or [] if x is not None and getattr(x, "conId", 0)), None)
        if c is None:
            if symbol not in self._unknown:
                log.warning("IBKR could not identify %s: no quotes or history for it", symbol)
            self._unknown.add(symbol)
            return None
        self._remember(c)
        self._unknown.discard(symbol)
        return self._contracts[symbol]

    def _when_ready(self, symbol: str, fn) -> None:
        """Run fn(contract) now if the ticker is qualified, else after the lookup finishes."""
        c = self._contracts.get(symbol)
        if c is not None:
            fn(c)
            return
        first = symbol not in self._waiting
        self._waiting.setdefault(symbol, []).append(fn)
        if first:
            asyncio.get_running_loop().create_task(self._qualify_then_run(symbol))

    async def _qualify_then_run(self, symbol: str) -> None:
        c = await self.qualify(symbol)
        for fn in self._waiting.pop(symbol, []):
            if c is None:
                continue
            try:
                fn(c)
            except Exception:  # noqa: BLE001
                log.exception("market data request failed for %s", symbol)

    def subscribe(self, symbol: str, tick_by_tick: bool = False) -> None:
        """Quotes and last sale. Tick-by-tick is handed out by the slot manager (set_tick_by_tick), because
        IBKR limits how many tickers can stream it at once."""
        def go(c):
            if symbol not in self._tickers:
                self._tickers[symbol] = self.ib.reqMktData(c, genericTickList="236")   # 236 = shortable shares
            if tick_by_tick and symbol not in self._tbt:
                self.ib.reqTickByTickData(c, "AllLast")
                self._tbt.add(symbol)
        self._when_ready(symbol, go)

    def set_tick_by_tick(self, symbols) -> None:
        """Stream tick-by-tick trades for exactly these symbols (SPEC §9 slots). [VERIFY limit, §16 test 7]"""
        want = set(symbols)
        for s in list(self._tbt - want):
            try:
                if s in self._contracts:
                    self.ib.cancelTickByTickData(self._contracts[s], "AllLast")
            except Exception:  # noqa: BLE001
                log.exception("cancel tick-by-tick failed for %s", s)
            self._tbt.discard(s)
        for s in sorted(want - self._tbt):
            self.subscribe(s)
            self._tbt.add(s)

            def go(c, s=s):
                if s not in self._tbt:                     # slot taken away while looking it up
                    return
                try:
                    self.ib.reqTickByTickData(c, "AllLast")
                except Exception:  # noqa: BLE001 - over the account's limit: the ticker stays without a slot
                    log.exception("tick-by-tick request failed for %s", s)
                    self._tbt.discard(s)
            self._when_ready(s, go)

    def has_tick_by_tick(self, symbol: str) -> bool:
        return symbol in self._tbt

    # ---------------------------------------------------------- Level 2 and history
    def subscribe_depth(self, symbol: str) -> None:
        """SMART depth (all exchanges you subscribe to). Needs depth subscriptions, e.g. NASDAQ
        TotalView-OpenView + its EDS add-on for API use. IBKR allows 3 depth requests at a time on a
        small account, so only the focused ticker gets one."""
        if symbol in self._depth:
            return
        for old in list(self._depth):
            self.unsubscribe_depth(old)
        rows = int(self.cfg.get("data", {}).get("depth_rows", 50)) if hasattr(self, "cfg") else 50
        self._depth[symbol] = None                         # reserved while the ticker is looked up

        def go(c):
            if symbol not in self._depth:                  # focus moved on meanwhile
                return
            try:
                self._depth[symbol] = self.ib.reqMktDepth(c, numRows=rows, isSmartDepth=True)
            except Exception:  # noqa: BLE001 - no subscription: the panel says so
                log.exception("market depth request failed")
        self._when_ready(symbol, go)

    def unsubscribe_depth(self, symbol: str) -> None:
        if symbol in self._depth:
            try:
                if self._depth[symbol] is not None:
                    self.ib.cancelMktDepth(self._contracts[symbol], isSmartDepth=True)
            except Exception:  # noqa: BLE001
                pass
            del self._depth[symbol]

    def depth(self, symbol: str):
        t = self._depth.get(symbol)
        if t is None:
            return None
        bids = [(D(l.price), int(l.size), l.marketMaker) for l in (t.domBids or [])]
        asks = [(D(l.price), int(l.size), l.marketMaker) for l in (t.domAsks or [])]
        return (bids, asks) if bids or asks else None

    async def intraday_history(self, symbol: str) -> list:
        c = await self.qualify(symbol)
        if c is None:
            return []
        bars = await self.ib.reqHistoricalDataAsync(c, endDateTime="", durationStr="1 D",
                                                    barSizeSetting="1 min", whatToShow="TRADES", useRTH=False,
                                                    formatDate=2)
        today = dt.datetime.now(ET).date()
        out = []
        for b in bars or []:
            d = b.date if isinstance(b.date, dt.datetime) else None
            if d is None:
                continue
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            if d.astimezone(ET).date() != today:
                continue
            out.append((int(d.timestamp()), b.open, b.high, b.low, b.close, int(b.volume or 0)))
        return out

    async def multiday_history(self, symbol: str, days: int = 5) -> list[dict]:
        c = await self.qualify(symbol)
        if c is None:
            return []
        bars = await self.ib.reqHistoricalDataAsync(c, endDateTime="", durationStr=f"{days + 1} D",
                                                    barSizeSetting="5 mins", whatToShow="TRADES", useRTH=False,
                                                    formatDate=2)
        today = dt.datetime.now(ET).date()
        out = []
        for b in bars or []:
            d = b.date if isinstance(b.date, dt.datetime) else None
            if d is None:
                continue
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            if d.astimezone(ET).date() >= today:
                continue
            out.append({"time": int(d.timestamp()), "open": b.open, "high": b.high, "low": b.low, "close": b.close,
                        "volume": int(b.volume or 0)})
        return out

    async def prev_day_1m(self, symbol: str) -> list[dict]:
        c = await self.qualify(symbol)
        if c is None:
            return []
        bars = await self.ib.reqHistoricalDataAsync(c, endDateTime="", durationStr="2 D",
                                                    barSizeSetting="1 min", whatToShow="TRADES", useRTH=False,
                                                    formatDate=2)
        today = dt.datetime.now(ET).date()
        out, days = [], set()
        for b in bars or []:
            d = b.date if isinstance(b.date, dt.datetime) else None
            if d is None:
                continue
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            day = d.astimezone(ET).date()
            if day >= today:
                continue
            days.add(day)
            out.append((day, {"time": int(d.timestamp()), "open": b.open, "high": b.high, "low": b.low,
                              "close": b.close, "volume": int(b.volume or 0)}))
        last = max(days) if days else None
        return [b for day, b in out if day == last]

    async def recent_5s(self, symbol: str) -> list:
        c = await self.qualify(symbol)
        if c is None:
            return []
        bars = await self.ib.reqHistoricalDataAsync(c, endDateTime="", durationStr="3600 S",
                                                    barSizeSetting="5 secs", whatToShow="TRADES", useRTH=False,
                                                    formatDate=2)
        out = []
        for b in bars or []:
            d = b.date if isinstance(b.date, dt.datetime) else None
            if d is None:
                continue
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            out.append((int(d.timestamp()), b.open, b.high, b.low, b.close, int(b.volume or 0)))
        return out

    async def daily_history(self, symbol: str) -> list[dict]:
        c = await self.qualify(symbol)
        if c is None:
            return []
        bars = await self.ib.reqHistoricalDataAsync(c, endDateTime="", durationStr="1 Y",
                                                    barSizeSetting="1 day", whatToShow="TRADES", useRTH=True)
        out = []
        today = dt.datetime.now(ET).date()
        for b in bars or []:
            d = b.date if isinstance(b.date, dt.date) else dt.date.fromisoformat(str(b.date)[:10])
            if d >= today:
                continue
            t = int(dt.datetime(d.year, d.month, d.day, tzinfo=ET).timestamp())
            out.append({"time": t, "open": b.open, "high": b.high, "low": b.low, "close": b.close, "volume": int(b.volume)})
        return out

    def unsubscribe(self, symbol: str) -> None:
        if symbol in self._tickers and symbol not in self._tbt:
            self.ib.cancelMktData(self._contracts[symbol])
            del self._tickers[symbol]

    def prev_close(self, symbol: str):
        t = self._tickers.get(symbol)
        v = getattr(t, "close", None) if t else None
        return D(v) if v and v == v and v > 0 else None

    def last(self, symbol: str):
        t = self._tickers.get(symbol)
        v = getattr(t, "last", None) if t else None
        return D(v) if v and v == v and v > 0 else None

    async def scan(self, code: str, rows: int = 50, above_price=None, below_price=None) -> list[str]:
        """One IBKR scanner list (US stocks), e.g. TOP_PERC_GAIN, HOT_BY_VOLUME, TOP_OPEN_PERC_GAIN."""
        sub = ScannerSubscription(instrument="STK", locationCode="STK.US.MAJOR", scanCode=code, numberOfRows=rows)
        if above_price:
            sub.abovePrice = float(above_price)
        if below_price:
            sub.belowPrice = float(below_price)
        data = await asyncio.wait_for(self.ib.reqScannerDataAsync(sub), 20)
        for d in data:
            self._remember(d.contractDetails.contract)
        return [d.contractDetails.contract.symbol for d in data]

    async def day_snapshots(self, symbols: list[str]) -> list[dict]:
        """Previous close, open, high, last and volume per ticker from one market data snapshot (volume in shares,
        checked on the account 2026-12-21). Scans accept IBKR's 15-minute delayed data where the account has no
        real-time subscription (rows are marked delayed); the live engine never uses delayed ticks (_on_tickers).
        Missing fields are filled from historical bars when IBKR serves them."""
        cs = []
        for s in symbols:
            c = await self.qualify(s)
            if c is not None:
                cs.append(c)
        out = []
        self.ib.reqMarketDataType(3)                   # 3 = real-time where subscribed, else delayed
        try:
            for i in range(0, len(cs), 40):
                try:
                    ts = await asyncio.wait_for(self.ib.reqTickersAsync(*cs[i:i + 40]), 30)
                except Exception:  # noqa: BLE001 - a slow or refused batch is skipped
                    log.exception("snapshot batch failed")
                    continue
                for t in ts:
                    f = lambda v: float(v) if v is not None and v == v and v > 0 else None  # noqa: E731
                    out.append({"symbol": t.contract.symbol, "prev_close": f(t.close), "open": f(t.open),
                                "high": f(t.high), "last": f(t.last) or f(t.close), "volume": f(t.volume),
                                "delayed": getattr(t, "marketDataType", 1) in (3, 4)})
        finally:
            self.ib.reqMarketDataType(1)
        sem = asyncio.Semaphore(6)

        async def fill(r):
            if r["last"] and r["prev_close"] and r["open"] and r["high"]:
                return r
            async with sem:
                try:
                    h = await self.day_from_history(r["symbol"])
                except Exception:  # noqa: BLE001 - no history permission either: keep what the snapshot had
                    return r
            return {**r, **{k: v for k, v in (h or {}).items() if v is not None and not r.get(k)}}
        return list(await asyncio.gather(*(fill(r) for r in out)))

    async def day_from_history(self, symbol: str) -> dict | None:
        c = await self.qualify(symbol)
        if c is None:
            return None
        daily = await asyncio.wait_for(self.ib.reqHistoricalDataAsync(
            c, endDateTime="", durationStr="5 D", barSizeSetting="1 day", whatToShow="TRADES", useRTH=True), 30)
        ext = await asyncio.wait_for(self.ib.reqHistoricalDataAsync(
            c, endDateTime="", durationStr="1 D", barSizeSetting="15 mins", whatToShow="TRADES", useRTH=False,
            formatDate=2), 30)
        return day_row(symbol, daily or [], ext or [])

    async def day_minutes(self, symbol: str, day: dt.date) -> list[tuple]:
        """One past (or today's) regular-hours day of 1-minute bars [(t, o, h, l, c)], for the mover timing stats."""
        c = await self.qualify(symbol)
        if c is None:
            return []
        end = dt.datetime.combine(day, dt.time(16, 0), ET).astimezone(dt.timezone.utc).strftime("%Y%m%d-%H:%M:%S")
        bars = await asyncio.wait_for(self.ib.reqHistoricalDataAsync(
            c, endDateTime=end, durationStr="1 D", barSizeSetting="1 min", whatToShow="TRADES", useRTH=True,
            formatDate=2), 60)
        out = []
        for b in bars or []:
            d = b.date if isinstance(b.date, dt.datetime) else None
            if d is None:
                continue
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            if d.astimezone(ET).date() == day:
                out.append((int(d.timestamp()), float(b.open), float(b.high), float(b.low), float(b.close)))
        return out

    async def rth_close(self, symbol: str):
        """Today's 4:00 PM close (regular hours daily bar)."""
        c = await self.qualify(symbol)
        if c is None:
            return None
        bars = await self.ib.reqHistoricalDataAsync(c, endDateTime="", durationStr="1 D", barSizeSetting="1 day",
                                                    whatToShow="TRADES", useRTH=True)
        return float(bars[-1].close) if bars else None

    async def scan_top_gainers(self, rows: int = 50) -> list[str]:
        """IBKR top % gainers. [VERIFY coverage in pre-market and after-hours (SPEC §11)]"""
        sub = ScannerSubscription(instrument="STK", locationCode="STK.US.MAJOR", scanCode="TOP_PERC_GAIN",
                                  numberOfRows=rows)
        data = await self.ib.reqScannerDataAsync(sub)
        for d in data:
            self._remember(d.contractDetails.contract)    # scanner rows come already identified
        return [d.contractDetails.contract.symbol for d in data]

    def _on_tickers(self, tickers) -> None:
        for t in tickers:
            if getattr(t, "marketDataType", 1) in (3, 4):
                continue                                   # delayed data (scan snapshots): never trade on it
            sym = t.contract.symbol
            h = getattr(t, "halted", None)                 # tick 49: 0 = trading, 1 = halted, 2 = volatility pause
            if h is not None and h == h and h >= 0:
                halted = h > 0
                if self._halted.get(sym) != halted:
                    self._halted[sym] = halted
                    self._emit(HaltEvent(sym, halted, "LULD volatility pause" if h == 2 else "halted" if halted else ""))
            if t.bid and t.ask and t.bid > 0 and t.ask > 0:
                bs, as_ = getattr(t, "bidSize", 0), getattr(t, "askSize", 0)
                self._emit(QuoteEvent(sym, Quote(D(t.bid), D(t.ask), t.time.timestamp() if t.time else 0.0,
                                                 int(bs) if bs and bs == bs else 0, int(as_) if as_ and as_ == as_ else 0)))
            if sym in self._tbt:
                for tbt in (t.tickByTicks or []):
                    if hasattr(tbt, "price") and hasattr(tbt, "size"):
                        self._emit(TradeEvent(sym, tbt.time.timestamp(), D(tbt.price), int(tbt.size)))
            elif t.last and t.last == t.last and t.last > 0 and t.time:
                # Watched movers without a tick-by-tick slot: record from last-sale updates (coarser).
                key = (t.last, t.lastSize, t.volume)
                if self._last_trade_key.get(sym) != key:
                    self._last_trade_key[sym] = key
                    self._emit(TradeEvent(sym, t.time.timestamp(), D(t.last), int(t.lastSize or 0)))

    def shortable_shares(self, symbol: str) -> int | None:
        t = self._tickers.get(symbol)
        v = getattr(t, "shortableShares", None) if t else None
        return int(v) if v and v == v else None          # NaN -> unknown -> short blocked

    def shortable_level(self, symbol: str) -> float | None:
        """Tick 46: > 2.5 at least 1,000 shares available; > 1.5 shortable if a locate is found; <= 1.5 not shortable."""
        t = self._tickers.get(symbol)
        v = getattr(t, "shortable", None) if t else None
        return float(v) if v is not None and v == v else None

    def overnight_eligible(self, symbol: str) -> bool:
        return False                                      # [VERIFY] fail closed until eligibility is checked (§13)

    # ---------------------------------------------------------- orders
    def place(self, spec: OrderSpec) -> int:
        o = to_ib_order(spec, self.trigger_method)
        o.account = self._account
        trade = self.ib.placeOrder(self.contract(spec.symbol), o)
        oid = trade.order.orderId
        self._trades[oid] = trade
        self._last_request[oid] = "place"
        return oid

    def modify(self, order_id: int, spec: OrderSpec) -> None:
        trade = self._trades.get(order_id)
        if trade is None:
            self._emit(OrderError(order_id, "modify", "unknown order"))
            return
        apply_spec(trade.order, spec, self.trigger_method)
        self._last_request[order_id] = "modify"
        self.ib.placeOrder(trade.contract, trade.order)

    def cancel(self, order_id: int) -> None:
        trade = self._trades.get(order_id)
        if trade is None:
            self._emit(OrderError(order_id, "cancel", "unknown order"))
            return
        self._last_request[order_id] = "cancel"
        self.ib.cancelOrder(trade.order)

    def _broker_order(self, trade) -> BrokerOrder:
        o, st = trade.order, trade.orderStatus
        return BrokerOrder(o.orderId, spec_from_ib(trade.contract.symbol, o),
                           map_status(st.status, o.orderType, self.submitted_means_triggered),
                           int(st.filled or 0), D(st.avgFillPrice or 0))

    def _on_order_status(self, trade) -> None:
        self._trades[trade.order.orderId] = trade
        self._emit(OrderUpdate(self._broker_order(trade)))

    def _on_exec(self, trade, fill) -> None:
        if fill.execution.execId in self._seen_exec:
            return
        self._seen_exec.add(fill.execution.execId)
        ex = fill.execution
        self._emit(FillEvent(Fill(trade.order.orderId, trade.contract.symbol,
                                  Action.BUY if ex.side == "BOT" else Action.SELL,
                                  int(ex.shares), D(ex.price), ex.time.timestamp(), ZERO)))

    def _on_commission(self, trade, fill, report) -> None:
        # Commissions arrive after the fill. They go to the cost ledger only, never to the loss counters.
        self._emit(CommissionEvent(trade.contract.symbol, D(report.commission or 0)))

    def _on_error(self, req_id: int, code: int, msg: str, contract=None) -> None:
        if code in DATA_ERRORS and contract is not None and getattr(contract, "symbol", ""):
            self.data_problems[contract.symbol] = f"{code}: {msg[:140]}"
        if req_id in self._trades:
            # 2xxx codes are informational warnings (e.g. 2109 outside-RTH notices); don't treat as rejects
            if 2100 <= code < 2200:
                return
            self._emit(OrderError(req_id, self._last_request.get(req_id, "place"), f"{code}: {msg}"))

    # ---------------------------------------------------------- queries
    def positions(self) -> dict[str, BrokerPosition]:
        out = {}
        for p in self.ib.positions(self._account):
            if p.position:
                out[p.contract.symbol] = BrokerPosition(p.contract.symbol, int(p.position), D(p.avgCost))
        return out

    def open_orders(self) -> list[BrokerOrder]:
        return [self._broker_order(t) for t in self.ib.openTrades()]

    def account(self) -> AccountSnapshot:
        vals = {v.tag: v.value for v in self.ib.accountValues(self._account) if v.currency in ("USD", "")}
        bp = D(vals.get("BuyingPower", "0"))
        # [VERIFY] SPEC wants net liquidation at the previous close. IBKR exposes
        # PreviousDayEquityWithLoanValue; for a cash/small margin account it should equal prior net liq.
        prev = vals.get("PreviousDayEquityWithLoanValue") or vals.get("NetLiquidation", "0")
        return AccountSnapshot(bp, D(prev), [self._account])
