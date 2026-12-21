"""Simulated broker (SPEC §14 Tests): fills from top of book, simulated stop-limits with a
double bid/ask trigger, and hooks to inject fills, rejects, disconnects and race conditions.

Requests from the engine (place/modify/cancel) go into an inbound queue. Broker answers go into an
outbound queue. With `auto=True` both are processed at once, which is what the demo uses. With
`auto=False` a test controls exactly when the broker processes a request (`process()`), when the
engine hears about it (`deliver()`), and can move the market in between: that is how races are built.

Positions are allowed to go short from long (and vice versa) exactly like IBKR, which does not block an
oversized sell. That lets tests prove the engine never causes it.
"""
from __future__ import annotations

import copy
import itertools
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal

from ..models import ZERO, Action, BrokerOrder, D, Fill, OrderSpec, OrderStatus, OrderType, Quote, TIF
from .base import (AccountSnapshot, BrokerAdapter, BrokerPosition, ConnectionEvent, FillEvent,
                   HaltEvent, OrderError, OrderUpdate, QuoteEvent, TradeEvent)


@dataclass
class _SimOrder:
    order: BrokerOrder
    through_count: int = 0          # consecutive quotes through the stop
    triggered: bool = False


@dataclass
class _Pos:
    qty: int = 0
    avg: Decimal = ZERO


class SimBroker(BrokerAdapter):
    def __init__(self, cfg=None, auto: bool = True, buying_power="8000", net_liq="2000",
                 trigger_count: int | None = None, commission_per_order="0.35"):
        self.auto = auto
        self._listener = None
        self._connected = True
        self._ids = itertools.count(1)
        self.orders: dict[int, _SimOrder] = {}
        self.pos: dict[str, _Pos] = {}
        self.quotes: dict[str, Quote] = {}
        self.inbound: deque = deque()
        self.outbound: deque = deque()
        self.reject_next: dict[str, str] = {}        # request kind -> message
        self.max_fill_per_quote: int | None = None   # simulate partial fills
        self.buying_power = D(buying_power)
        self.net_liq = D(net_liq)
        self.shortable: dict[str, int] = {}
        self.overnight_ok: set[str] = set()
        self.trigger_count = trigger_count if trigger_count is not None else (
            int(cfg.broker.sim.stop_trigger_count) if cfg is not None else 2)
        self.commission = D(commission_per_order)
        self.commission_model = None                 # optional (action, qty, price) -> Decimal
        self.halted: set[str] = set()                # nothing executes in a halted symbol
        self.fill_log: list[Fill] = []
        self.min_qty_seen: dict[str, int] = {}       # for invariant tests: lowest position reached
        self.max_qty_seen: dict[str, int] = {}
        self.now = 0.0

    # ------------------------------------------------------------ plumbing
    def set_listener(self, fn) -> None:
        self._listener = fn

    @property
    def connected(self) -> bool:
        return self._connected

    def _emit(self, ev) -> None:
        self.outbound.append(ev)
        if self.auto:
            self.deliver()

    def deliver(self, n: int | None = None) -> int:
        """Hand queued broker events to the engine."""
        k = 0
        while self.outbound and (n is None or k < n):
            ev = self.outbound.popleft()
            k += 1
            if self._listener:
                self._listener(ev)
        return k

    def process(self, n: int | None = None) -> int:
        """Let the broker act on queued engine requests."""
        k = 0
        while self.inbound and (n is None or k < n):
            kind, args = self.inbound.popleft()
            k += 1
            getattr(self, f"_do_{kind}")(*args)
        return k

    def run(self) -> None:
        """Process and deliver until nothing is left (engine reactions can queue more)."""
        for _ in range(10_000):
            if not self.inbound and not self.outbound:
                return
            self.process()
            self.deliver()
        raise RuntimeError("sim did not settle")

    def _request(self, kind: str, *args) -> None:
        self.inbound.append((kind, args))
        if self.auto:
            self.process()

    # ------------------------------------------------------------ requests
    def place(self, spec: OrderSpec) -> int:
        oid = next(self._ids)
        self._request("place", oid, copy.deepcopy(spec))
        return oid

    def modify(self, order_id: int, spec: OrderSpec) -> None:
        self._request("modify", order_id, copy.deepcopy(spec))

    def cancel(self, order_id: int) -> None:
        self._request("cancel", order_id)

    def _reject(self, kind: str, oid: int) -> bool:
        if kind in self.reject_next:
            msg = self.reject_next.pop(kind)
            self._emit(OrderError(oid, kind, msg))
            return True
        return False

    def _do_place(self, oid: int, spec: OrderSpec) -> None:
        if not self._connected:
            self._emit(OrderError(oid, "place", "not connected"))
            return
        if self._reject("place", oid):
            bo = BrokerOrder(oid, spec, OrderStatus.REJECTED)
            self.orders[oid] = _SimOrder(bo)
            self._emit(OrderUpdate(copy.deepcopy(bo)))
            return
        so = _SimOrder(BrokerOrder(oid, spec, OrderStatus.WORKING))
        self.orders[oid] = so
        self._emit(OrderUpdate(copy.deepcopy(so.order)))
        self._match(so)
        if spec.tif is TIF.IOC and so.order.status.live:
            so.order.status = OrderStatus.CANCELLED          # IOC remainder cancelled at once
            self._emit(OrderUpdate(copy.deepcopy(so.order)))

    def _do_modify(self, oid: int, spec: OrderSpec) -> None:
        so = self.orders.get(oid)
        if not self._connected:
            self._emit(OrderError(oid, "modify", "not connected"))
            return
        if so is None or not so.order.status.live:
            self._emit(OrderError(oid, "modify", "order is not active"))
            return
        if self._reject("modify", oid):
            return
        if spec.qty < so.order.filled:
            self._emit(OrderError(oid, "modify", "quantity below filled"))
            return
        was_stop = so.order.spec.order_type is OrderType.STP_LMT
        so.order.spec = spec
        if spec.order_type is OrderType.LMT:
            so.triggered = False
            if so.order.status is OrderStatus.TRIGGERED:
                so.order.status = OrderStatus.WORKING
        elif was_stop and not so.triggered:
            so.through_count = 0
        if spec.qty == so.order.filled:
            so.order.status = OrderStatus.FILLED
        self._emit(OrderUpdate(copy.deepcopy(so.order)))
        self._match(so)

    def _do_cancel(self, oid: int) -> None:
        so = self.orders.get(oid)
        if not self._connected:
            self._emit(OrderError(oid, "cancel", "not connected"))
            return
        if so is None or not so.order.status.live:
            self._emit(OrderError(oid, "cancel", "order is not active"))
            return
        if self._reject("cancel", oid):
            return
        so.order.status = OrderStatus.CANCELLED
        self._emit(OrderUpdate(copy.deepcopy(so.order)))

    # ------------------------------------------------------------ market
    def set_quote(self, symbol: str, bid, ask, ts: float | None = None) -> None:
        if ts is not None:
            self.now = ts
        q = Quote(D(bid), D(ask), self.now)
        self.quotes[symbol] = q
        self._emit(QuoteEvent(symbol, q))
        for so in list(self.orders.values()):
            if so.order.spec.symbol == symbol and so.order.status.live:
                self._check_trigger(so, q)
                self._match(so)

    def subscribe_depth(self, symbol: str) -> None:
        self.depth_on = getattr(self, "depth_on", set())
        self.depth_on.add(symbol)

    def depth(self, symbol: str):
        """Demo Level 2: a made-up book around the quote (sizes change as the quote moves)."""
        q = self.quotes.get(symbol)
        if q is None or symbol not in getattr(self, "depth_on", set()):
            return None
        import random as _r
        rnd = _r.Random(hash((symbol, str(q.bid), str(q.ask), int(self.now) // 2)))
        venues = ["NSDQ", "ARCA", "EDGX", "BATS", "MEMX", "IEX", "NYSE", "BYX"]
        # 40 levels a side; now and then a large resting order, like a real small-cap book
        size = lambda: rnd.randint(1, 40) * 100 * (rnd.choice([8, 15, 25]) if rnd.random() < 0.06 else 1)
        bids = [(q.bid - D("0.01") * i, size(), rnd.choice(venues)) for i in range(40)]
        asks = [(q.ask + D("0.01") * i, size(), rnd.choice(venues)) for i in range(40)]
        return bids, asks

    def set_halted(self, symbol: str, halted: bool, reason: str = "") -> None:
        if halted == (symbol in self.halted):
            return
        (self.halted.add if halted else self.halted.discard)(symbol)
        self._emit(HaltEvent(symbol, halted, reason))

    def print_trade(self, symbol: str, price, size: int, ts: float | None = None) -> None:
        if ts is not None:
            self.now = ts
        self._emit(TradeEvent(symbol, self.now, D(price), size))

    def _check_trigger(self, so: _SimOrder, q: Quote) -> None:
        s = so.order.spec
        if s.order_type is not OrderType.STP_LMT or so.triggered or s.symbol in self.halted:
            return
        through = (q.bid <= s.stop) if s.action is Action.SELL else (q.ask >= s.stop)
        so.through_count = so.through_count + 1 if through else 0
        if so.through_count >= self.trigger_count:
            so.triggered = True
            so.order.status = OrderStatus.TRIGGERED
            self._emit(OrderUpdate(copy.deepcopy(so.order)))

    def _match(self, so: _SimOrder) -> None:
        o = so.order
        if not o.status.live or o.status is OrderStatus.PENDING_SUBMIT:
            return
        if o.spec.symbol in self.halted:
            return
        if o.spec.order_type is OrderType.STP_LMT and not so.triggered:
            q = self.quotes.get(o.spec.symbol)
            if q is not None and so.through_count == 0:
                self._check_trigger(so, q)       # a stop placed/modified already through the market
            if not so.triggered:
                return
        q = self.quotes.get(o.spec.symbol)
        if q is None:
            return
        s = o.spec
        if s.action is Action.BUY and q.ask <= s.limit:
            px = q.ask
        elif s.action is Action.SELL and q.bid >= s.limit:
            px = q.bid
        else:
            return
        qty = o.remaining if self.max_fill_per_quote is None else min(o.remaining, self.max_fill_per_quote)
        if qty <= 0:
            return
        self._fill(so, qty, px)

    def _fill(self, so: _SimOrder, qty: int, px: Decimal) -> None:
        o = so.order
        o.avg_fill = (o.avg_fill * o.filled + px * qty) / (o.filled + qty)
        o.filled += qty
        if o.remaining == 0:
            o.status = OrderStatus.FILLED
        sym, sgn = o.spec.symbol, o.spec.action.sign
        p = self.pos.setdefault(sym, _Pos())
        new = p.qty + sgn * qty
        if p.qty == 0 or (p.qty > 0) == (sgn > 0):
            p.avg = (p.avg * abs(p.qty) + px * qty) / abs(new) if new else ZERO
        elif (new > 0) != (p.qty > 0) and new != 0:
            p.avg = px                                   # flipped through zero
        p.qty = new
        if new == 0:
            p.avg = ZERO
        self.min_qty_seen[sym] = min(self.min_qty_seen.get(sym, 0), new)
        self.max_qty_seen[sym] = max(self.max_qty_seen.get(sym, 0), new)
        fee = self.commission_model(o.spec.action, qty, px) if self.commission_model else self.commission
        f = Fill(o.order_id, sym, o.spec.action, qty, px, self.now, fee)
        self.fill_log.append(f)
        self._emit(FillEvent(f))
        self._emit(OrderUpdate(copy.deepcopy(o)))

    # ------------------------------------------------------------ fault injection
    def disconnect(self) -> None:
        self._connected = False
        self._emit(ConnectionEvent(False))

    def reconnect(self) -> None:
        self._connected = True
        self._emit(ConnectionEvent(True))

    def outside_trade(self, symbol: str, action: Action, qty: int, px) -> None:
        """A trade placed in TWS/web/mobile: changes the position with no app order (SPEC §6.9)."""
        so = _SimOrder(BrokerOrder(next(self._ids), OrderSpec(symbol, action, qty, OrderType.LMT, D(px),
                                                              ref="tws"), OrderStatus.WORKING))
        self._fill(so, qty, D(px))

    def outside_order(self, symbol: str, spec: OrderSpec) -> int:
        oid = next(self._ids)
        self.orders[oid] = _SimOrder(BrokerOrder(oid, spec, OrderStatus.WORKING))
        return oid

    # ------------------------------------------------------------ queries
    def positions(self) -> dict[str, BrokerPosition]:
        return {s: BrokerPosition(s, p.qty, p.avg) for s, p in self.pos.items() if p.qty != 0}

    def open_orders(self) -> list[BrokerOrder]:
        return [copy.deepcopy(so.order) for so in self.orders.values() if so.order.status.live]

    def account(self) -> AccountSnapshot:
        return AccountSnapshot(self.buying_power, self.net_liq, ["DUSIM001"])

    def shortable_shares(self, symbol: str) -> int | None:
        return self.shortable.get(symbol, 0)

    def overnight_eligible(self, symbol: str) -> bool:
        return symbol in self.overnight_ok

    def has_tick_by_tick(self, symbol: str) -> bool:
        return symbol not in getattr(self, "no_tbt", set())   # tests can take a slot away

    def stop_orders(self, symbol: str) -> list[BrokerOrder]:
        return [so.order for so in self.orders.values()
                if so.order.spec.symbol == symbol and so.order.status.live]
