"""Engine: order manager, exit engine and Position Guard (SPEC §5, §6).

Single-threaded and event-driven: the broker adapter calls `on_event`, the UI calls the command
methods, and a 1-second `tick()` runs the Position Guard. Every handler ends with `_drive(symbol)`,
which moves a ticker's orders toward the state they should be in without ever breaking the
Order Safety Invariant (SPEC §6.1): reduce or cancel first, then add, and never add while a request
on that ticker is unconfirmed.
"""
from __future__ import annotations

import datetime as dt
import itertools
import json
import logging
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Callable

from .broker.base import (BrokerAdapter, CommissionEvent, ConnectionEvent, FillEvent, HaltEvent, OrderError, OrderUpdate,
                          QuoteEvent, TradeEvent)
from .market.state import TickerState
from .models import (ZERO, Action, Alert, D, EntryPreview, OrderSpec, OrderStatus, OrderType, Quote, Rejection,
                     Role, Side, TIF)
from .orders.ledger import SymbolLedger, TrackedOrder
from .sessions import Session, SessionClock
from .halts import band_risk

log = logging.getLogger(__name__)
from .sizing import R_MULTIPLES, min_stop_distance, plan_entry

REF_PREFIX = "ta"


# ====================================================================== state
@dataclass
class Trade:
    trade_id: str
    symbol: str
    side: Side
    risk_level: Decimal                 # original risk level (R is measured from it)
    stop_price: Decimal                 # current price of the main stop
    big: bool = False
    held: int = 0
    avg: Decimal = ZERO
    r: Decimal | None = None            # R per share, locked when the entry order is done
    r_locked: bool = False
    realized: Decimal = ZERO            # P&L of exits so far, before commissions
    entry_filled: int = 0
    target_r: Decimal | None = None
    target_price: Decimal | None = None
    target_size: Decimal = Decimal(1)
    exit_all: bool = False              # full exit in progress
    exit_reason: str = ""
    kill_fired: bool = False
    exit_backlog: int = 0               # shares owed an immediate exit after a cancel/replace
    adopted: bool = False               # rebuilt from the broker (restart or guard)
    no_auto_stop: bool = False          # adopted with no known level: the trader must set the stop
    closed: bool = False
    opened_ts: float = 0.0
    costs: Decimal = ZERO               # commissions and fees charged to this trade
    exit_qty: int = 0
    exit_value: Decimal = ZERO          # sum of exit price x shares, for the average exit price
    no_auto_target: bool = False        # trader turned the automatic 5R exit off for this trade
    marked_price: Decimal | None = None  # the target the trader clicked or keyed (not the automatic 5R)
    setup: str = ""                     # journal setup tag: long, back-side short, front-side short, + conditional
    entry_cap: Decimal | None = None    # the entry order's limit (cap)
    entry_mid: Decimal | None = None    # quote midpoint when the entry was sent (slippage reference)
    stop_moves: list = field(default_factory=list)   # [ts, price, why]
    mfe: Decimal = ZERO                 # best move in the trade's favour, $/share from the average entry
    mae: Decimal = ZERO                 # worst move against it, $/share (a positive number)
    slip_entry: Decimal = ZERO          # execution cost vs the decision price, $ (positive = worse), entries
    slip_exit: Decimal = ZERO           # same for exits (stops measured from the stop price)
    latency_sum: float = 0.0            # decision -> fill seconds, summed over fills
    fills: int = 0

    def to_json(self) -> dict:
        d = asdict(self)
        return {k: (str(v) if isinstance(v, Decimal) else (v.value if isinstance(v, Side) else v))
                for k, v in d.items()}

    @classmethod
    def from_json(cls, d: dict) -> "Trade":
        dec = {"risk_level", "stop_price", "avg", "r", "realized", "target_r", "target_price", "target_size",
               "costs", "exit_value", "entry_cap", "entry_mid", "mfe", "mae", "slip_entry", "slip_exit", "marked_price"}
        kw = {k: (D(v) if k in dec and v is not None else v) for k, v in d.items()}
        kw["side"] = Side(kw["side"])
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in kw.items() if k in known})


@dataclass
class Conditional:
    """A conditional entry (SPEC §5.4): one-shot, fires when price trades through `trigger`."""
    cid: int
    symbol: str
    side: Side
    big: bool
    trigger: Decimal
    direction: int                      # +1 fires on a print above the trigger, -1 on a print below it
    level: Decimal | None               # risk level chosen when it was armed (None = automatic level)
    armed_ts: float
    state: str = "armed"                # armed | fired | expired | cancelled | blocked
    trade_id: str | None = None
    note: str = ""

    def to_json(self) -> dict:
        return {"id": self.cid, "side": self.side.value, "big": self.big, "trigger": float(self.trigger),
                "level": None if self.level is None else float(self.level), "state": self.state,
                "direction": "above" if self.direction > 0 else "below"}


@dataclass
class TickerUI:
    limit_since: float | None = None
    limit_side: str | None = None
    limit_alerted: float = -1e9
    trader_level: Decimal | None = None
    target_size: Decimal = Decimal(1)
    guard_block: str | None = None
    guard_strikes: int = 0
    guard_sticky: bool = False
    guard_first_seen: float = 0.0
    band_warned: bool = False
    preview: object = None


class EngineStore:
    """Trade journal state on disk (SQLite WAL), so a restart can reconcile (SPEC §14 Operations)."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS trades (trade_id TEXT PRIMARY KEY, symbol TEXT, "
                        "closed INTEGER, body TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, symbol TEXT, kind TEXT, body TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS journal (trade_id TEXT PRIMARY KEY, ts REAL, symbol TEXT, "
                        "setup TEXT, body TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS executions (ts REAL, symbol TEXT, trade_id TEXT, role TEXT, "
                        "session TEXT, body TEXT)")
        from .journal import ensure
        ensure(self)

    def set_thumb(self, trade_id: str, path: str) -> bool:
        r = self.db.execute("SELECT body FROM journal WHERE trade_id=?", (trade_id,)).fetchone()
        if not r:
            return False
        row = json.loads(r[0])
        row["thumb"] = path
        self.journal(row)
        return True

    def execution(self, row: dict) -> None:
        self.db.execute("INSERT INTO executions VALUES (?,?,?,?,?,?)", (row["ts"], row["symbol"], row["trade_id"],
                        row["role"], row.get("session", ""), json.dumps(row, default=str)))

    def executions(self, since: float = 0) -> list[dict]:
        return [json.loads(b) for (b,) in self.db.execute("SELECT body FROM executions WHERE ts >= ? ORDER BY ts",
                                                          (since,)).fetchall()]

    def journal(self, row: dict) -> None:
        self.db.execute("INSERT OR REPLACE INTO journal VALUES (?,?,?,?,?)",
                        (row["trade_id"], row["ts"], row["symbol"], row.get("setup", ""), json.dumps(row, default=str)))

    def journal_rows(self, since: float = 0) -> list[dict]:
        return [json.loads(b) for (b,) in self.db.execute("SELECT body FROM journal WHERE ts >= ? ORDER BY ts",
                                                          (since,)).fetchall()]

    def save_trade(self, t: Trade) -> None:
        self.db.execute("INSERT INTO trades VALUES (?,?,?,?) ON CONFLICT(trade_id) DO UPDATE SET "
                        "closed=excluded.closed, body=excluded.body",
                        (t.trade_id, t.symbol, int(t.closed), json.dumps(t.to_json())))

    def open_trades(self) -> dict[str, Trade]:
        rows = self.db.execute("SELECT body FROM trades WHERE closed = 0").fetchall()
        out = {}
        for (body,) in rows:
            t = Trade.from_json(json.loads(body))
            out[t.symbol] = t
        return out

    def log(self, ts: float, symbol: str | None, kind: str, body: dict) -> None:
        self.db.execute("INSERT INTO events VALUES (?,?,?,?)", (ts, symbol, kind, json.dumps(body, default=str)))


def round_half_up(x: Decimal) -> int:
    return int(x.to_integral_value(rounding=ROUND_HALF_UP))


# ====================================================================== engine
class Engine:
    def __init__(self, cfg, broker: BrokerAdapter, risk, store: EngineStore | None = None,
                 now: Callable[[], float] = time.time):
        self.cfg = cfg
        self.broker = broker
        self.risk = risk
        self.store = store or EngineStore(":memory:")
        self.now = now
        self.clock = SessionClock(cfg)
        self.markets: dict[str, TickerState] = {}
        self.ledgers: dict[str, SymbolLedger] = {}
        self.trades: dict[str, Trade] = {}
        self.ui: dict[str, TickerUI] = {}
        self.alerts: list[Alert] = []
        self.journal: list[dict] = []
        self.ready = False                  # connected and reconciled
        self._ids = itertools.count(1)
        self.listeners: list[Callable[[str | None], None]] = []
        self._queue: list = []
        self._open_risk_sent: dict[str, Decimal] = {}
        self.halted: dict[str, str] = {}             # symbol -> reason, from the broker's halt status
        self.pending_flip: dict[str, tuple] = {}     # symbol -> (new side, risk level, big)
        self.trade_hooks: list[Callable] = []       # (symbol, ts, price), e.g. the mover tracker
        self.signal_hooks: list[Callable] = []      # (symbol, ts, kind, detail): micro signals for the signal log
        self.close_hooks: list[Callable] = []       # (journal row) when a trade closes
        self.conditionals: dict[str, list[Conditional]] = {}
        self._cid = itertools.count(1)
        self._cond_cancel_day: dt.date | None = None
        self.intel = None                            # engine.intel.Intel when phases 4-5 are wired in
        self.patterns = None                         # engine.patterns.PatternBook (measured pattern odds)
        self.decisions: dict[int, dict] = {}         # order id -> price/quote when the app decided to send it
        self._depth = 0                     # >0 while handling an event or talking to the broker
        broker.set_listener(self.on_event)

    # ------------------------------------------------------------------ helpers
    def today(self) -> dt.date:
        return self.clock.risk_day(self.now())

    def _m(self, sym: str) -> TickerState:
        if sym not in self.markets:
            self.markets[sym] = TickerState(sym, self.clock, cfg=self.cfg)
        return self.markets[sym]

    def _l(self, sym: str) -> SymbolLedger:
        return self.ledgers.setdefault(sym, SymbolLedger(sym))

    def _u(self, sym: str) -> TickerUI:
        return self.ui.setdefault(sym, TickerUI(target_size=D(self.cfg.targets.default_size)))

    def alert(self, level: str, sym: str | None, text: str) -> None:
        a = Alert(level, sym, text, self.now())
        self.alerts.append(a)
        del self.alerts[:-200]
        self.store.log(a.ts, sym, "alert", {"level": level, "text": text})

    def _notify(self, sym: str | None) -> None:
        for fn in self.listeners:
            fn(sym)

    def quote(self, sym: str) -> Quote | None:
        return self._m(sym).quote

    def _spread_limit(self, side: Side, stop: Decimal, q: Quote | None) -> Decimal:
        spread = q.spread if q else ZERO
        lim = stop - side.sign * D(self.cfg.stops.limit_spread_mult) * spread
        return max(lim, Decimal("0.01"))

    def _ref(self, role: Role, t: Trade) -> str:
        return f"{REF_PREFIX}:{role.value}:{t.trade_id}:{t.side.value}:{t.risk_level}"

    def _save(self, t: Trade) -> None:
        self.store.save_trade(t)

    # ------------------------------------------------------------------ broker events
    def on_event(self, ev) -> None:
        """Broker events are queued and handled one at a time, never inside another handler or inside a
        broker request. So an order is always in the ledger before any answer about it is processed."""
        self._queue.append(ev)
        if self._depth == 0:
            self._drain()

    def _drain(self) -> None:
        self._depth += 1
        try:
            while self._queue:
                self._handle(self._queue.pop(0))
        finally:
            self._depth -= 1

    def _call_broker(self, fn, *args):
        self._depth += 1
        try:
            return fn(*args)
        finally:
            self._depth -= 1

    def _after_call(self) -> None:
        if self._depth == 0 and self._queue:
            self._drain()

    def _handle(self, ev) -> None:
        sym = None
        if isinstance(ev, QuoteEvent):
            sym = ev.symbol
            self._m(sym).on_quote(ev.quote)
            self._on_quote(sym)
            self._limit_state(sym)
        elif isinstance(ev, HaltEvent):
            sym = ev.symbol
            if ev.halted:
                self.halted[sym] = ev.reason or "halted"
                self.alert("critical", sym, f"TRADING HALTED ({self.halted[sym]}): orders cannot execute until it reopens")
            elif self.halted.pop(sym, None) is not None:
                self.alert("info", sym, "trading resumed")
                self._u(sym).limit_since = None
        elif isinstance(ev, TradeEvent):
            sym = ev.symbol
            m = self._m(sym)
            m.on_trade(ev.ts, ev.price, ev.size)
            for ts_, kind, detail in m.micro.drain():
                if kind == "hod_test_failed":
                    self.alert("info", sym, f"failed HOD test of {detail['high']}: back side")
                for hook in self.signal_hooks:
                    hook(sym, ts_, kind, detail)
            for hook in self.trade_hooks:
                hook(sym, ev.ts, ev.price)
            tr = self.trades.get(sym)
            if tr is not None and tr.held > 0:
                move = tr.side.sign * (D(ev.price) - tr.avg)
                tr.mfe = max(tr.mfe, move)
                tr.mae = max(tr.mae, -move)
            self._check_conditionals(sym, D(ev.price))
        elif isinstance(ev, OrderUpdate):
            sym = ev.order.spec.symbol
            self._on_order_update(ev)
        elif isinstance(ev, FillEvent):
            sym = ev.fill.symbol
            self._on_fill(ev)
        elif isinstance(ev, OrderError):
            sym = self._on_error(ev)
        elif isinstance(ev, CommissionEvent):
            self.risk.record_costs(ev.symbol, commissions=ev.amount)    # comes off the (virtual) balance
            if ev.symbol in self.trades:
                self.trades[ev.symbol].costs += D(ev.amount)
        elif isinstance(ev, ConnectionEvent):
            if ev.connected:
                self.alert("info", None, "broker reconnected: reconciling before entries unlock")
                self.reconcile()
            else:
                self.ready = False
                self.alert("critical", None, "broker disconnected: new entries blocked; broker stops stay in place")
        if sym:
            self._drive(sym)
            self._update_open_risk(sym)
            if isinstance(ev, (OrderUpdate, FillEvent, OrderError)) and not self._queue:
                self.guard_check(sym)       # only once every queued broker event has been applied
        self._notify(sym)

    def _find(self, oid: int) -> tuple[str, TrackedOrder] | tuple[None, None]:
        for sym, led in self.ledgers.items():
            if oid in led.orders:
                return sym, led.orders[oid]
        return None, None

    def _on_order_update(self, ev: OrderUpdate) -> None:
        o = ev.order
        sym, t = self._find(o.order_id)
        if t is None:
            return                                   # unknown order: the guard handles it
        t.status = o.status
        t.filled = o.filled
        if o.status is OrderStatus.TRIGGERED:
            t.triggered = True
        if t.pending is not None and _same(o.spec, t.pending):
            t.spec, t.pending = t.pending, None
        elif not o.status.live:
            t.pending = None
        if not o.status.live:
            t.cancel_sent = False
        if t.role is Role.ENTRY and not o.status.live:
            self._entry_done(sym)

    def _on_error(self, ev: OrderError) -> str | None:
        sym, t = self._find(ev.order_id)
        if t is None:
            self.alert("warn", None, f"broker error on unknown order {ev.order_id}: {ev.message}")
            return None
        if ev.request in ("modify", "cancel"):
            t.pending = None
            t.cancel_sent = False
            # The broker may have filled or cancelled the order before our request reached it. Ask the
            # broker what is live rather than retrying blindly; an order it no longer has covers nothing.
            if not any(b.order_id == t.order_id for b in self.broker.open_orders()):
                t.status = OrderStatus.CANCELLED if t.status.live else t.status
                return sym
        elif ev.request == "place":
            t.status = OrderStatus.REJECTED
            if t.role is Role.ENTRY:
                self._entry_done(sym)
        # A rejected modify leaves the previous order working unchanged, which is safe: warn so the trader
        # can retry. A protective order that failed to place, or a failed cancel, is critical.
        level = "warn" if (t.role is Role.ENTRY or ev.request == "modify") else "critical"
        self.alert(level, sym, f"{ev.request} rejected for {t.origin or t.role.value}: {ev.message}")
        return sym

    def _on_fill(self, ev: FillEvent) -> None:
        f = ev.fill
        sym, o = self._find(f.order_id)
        if o is None:
            return
        tr = self.trades.get(sym)
        if tr is None:
            return
        self.risk.record_costs(sym, commissions=f.commission)
        tr.costs += D(f.commission)
        self._record_execution(sym, o, f, tr)
        if o.role is Role.ENTRY:
            tr.avg = (tr.avg * tr.held + f.price * f.qty) / (tr.held + f.qty)
            tr.held += f.qty
            tr.entry_filled += f.qty
            if not tr.r_locked:
                tr.r = abs(tr.avg - tr.risk_level)
                self._set_default_target(tr)
            elif tr.target_r is not None and tr.r:
                # an add moves the average entry; R per share stays locked from the original entry
                tr.target_price = tr.avg + tr.side.sign * tr.target_r * tr.r
            self.store.log(f.ts, sym, "fill", {"role": "entry", "qty": f.qty, "px": str(f.price)})
        else:
            qty = min(f.qty, tr.held)
            tr.realized += tr.side.sign * (f.price - tr.avg) * qty
            tr.held -= qty
            tr.exit_qty += qty
            tr.exit_value += f.price * qty
            self.risk.record_costs(sym, exits=1)
            self.store.log(f.ts, sym, "fill", {"role": o.role.value, "qty": f.qty, "px": str(f.price)})
            if f.qty > qty:
                self.alert("critical", sym, f"exit fill of {f.qty} exceeded {qty} held: over-coverage")
        self._save(tr)
        if tr.held == 0 and not self._l(sym).entry_orders():
            self._close_trade(sym)

    def _entry_done(self, sym: str) -> None:
        tr = self.trades.get(sym)
        if tr is None:
            return
        if tr.held > 0 and not tr.r_locked:
            tr.r_locked = True
            tr.r = abs(tr.avg - tr.risk_level)
            self._set_default_target(tr)
            self._save(tr)
        if tr.held == 0 and tr.entry_filled == 0:
            tr.closed = True                         # entry never filled: nothing to journal as a trade
            self._save(tr)
            del self.trades[sym]

    def _close_trade(self, sym: str) -> None:
        tr = self.trades.pop(sym)
        tr.closed = True
        self._save(tr)
        self.risk.record_closed_trade(sym, tr.realized, self.today(), self.now())
        self._open_risk_sent[sym] = ZERO
        self.risk.set_open_risk(sym, ZERO)
        exit_avg = (tr.exit_value / tr.exit_qty) if tr.exit_qty else None
        net = tr.realized - tr.costs
        row = {"symbol": sym, "side": tr.side.value, "shares": tr.entry_filled,
               "avg": str(tr.avg), "exit_avg": None if exit_avg is None else str(exit_avg),
               "risk_level": str(tr.risk_level), "r": str(tr.r),
               "realized": str(tr.realized), "costs": str(tr.costs), "net": str(net),
               "reason": tr.exit_reason, "ts": self.now()}
        row.update(journal_extra(tr, exit_avg, net))
        self.journal.append(row)
        self.store.journal(row)
        for c in self.conditionals.get(sym, []):
            if c.trade_id == tr.trade_id and c.state == "fired":
                c.state = "expired"                  # SPEC §5.4: expires once its position is fully exited
        for hook in self.close_hooks:
            hook(row)
        ex = "—" if exit_avg is None else f"{exit_avg:.4f}".rstrip("0").rstrip(".")
        if exit_avg is not None and len(ex.split(".")[-1]) < 2:
            ex = f"{exit_avg:.2f}"
        self.alert("info", sym, f"trade closed: {tr.side.value} {tr.entry_filled} in {tr.avg:.2f} out {ex} · "
                                f"{tr.realized:+.2f} − costs {tr.costs:.2f} = net {net:+.2f}")
        if sym in self.pending_flip:
            self._finish_flip(sym)

    # ------------------------------------------------------------------ the driver
    def _drive(self, sym: str) -> None:
        """Bring a ticker's orders to where they should be, one safe step at a time."""
        led = self._l(sym)
        tr = self.trades.get(sym)
        held = tr.held if tr else 0
        q = self.quote(sym)

        # 1. Over-coverage: reduce first (SPEC §6.1). Applies even with no trade (held 0).
        excess = led.covered_worst() - held
        if excess > 0:
            for o in sorted(led.exit_orders(), key=lambda o: o.role is Role.EXIT):
                if excess <= 0:
                    break
                if o.busy:
                    continue
                cut = min(excess, o.remaining)
                if cut >= o.remaining:
                    self._cancel(o)
                else:
                    self._modify(o, _replace(o.spec, qty=o.spec.qty - cut))
                excess -= cut
            return
        if tr is None or held == 0:
            return

        # 2. Full exit in progress: convert every live stop into an immediate exit.
        if tr.exit_all:
            for o in led.stops():
                if not o.busy:
                    self._make_executable(sym, o)
        if led.any_busy():
            return                                     # wait for the broker before adding anything
        uncovered = held - led.covered_worst()
        if uncovered <= 0:
            return
        if tr.exit_all or tr.exit_backlog > 0:
            n = uncovered if tr.exit_all else min(uncovered, tr.exit_backlog)
            if q is None:
                return
            px = q.bid if tr.side is Side.LONG else q.ask
            self._place(sym, Role.EXIT, OrderSpec(sym, tr.side.exit_action, n, OrderType.LMT, px,
                                                  tif=TIF.DAY, outside_rth=True, ref=self._ref(Role.EXIT, tr)),
                        "exit")
            tr.exit_backlog = max(0, tr.exit_backlog - n)
            return
        # 3. Protect uncovered shares with the main stop (raise its quantity) or a new one.
        if tr.no_auto_stop:
            return
        main = self._main_stop(sym)
        if main is not None:
            self._modify(main, _replace(main.spec, qty=main.spec.qty + uncovered,
                                        limit=self._spread_limit(tr.side, main.spec.stop, q)))
        else:
            stop = tr.stop_price
            self._place(sym, Role.STOP, OrderSpec(sym, tr.side.exit_action, uncovered, OrderType.STP_LMT,
                                                  self._spread_limit(tr.side, stop, q), stop=stop, tif=TIF.GTC,
                                                  outside_rth=True, ref=self._ref(Role.STOP, tr)),
                        "original stop")

    def _update_open_risk(self, sym: str) -> None:
        """Open risk for the budget checks (SPEC §3): shares x distance to the stop on the losing side, plus
        the worst case of any entry order still working (its remaining shares x |cap - stop|)."""
        tr = self.trades.get(sym)
        led = self._l(sym)
        amt = ZERO
        if tr is not None:
            amt = led.open_risk(tr.side.sign, tr.avg, tr.held, tr.stop_price)
            for o in led.entry_orders():
                amt += o.worst_remaining * abs(o.spec.limit - tr.stop_price)
        if self._open_risk_sent.get(sym) != amt:
            self._open_risk_sent[sym] = amt
            self.risk.set_open_risk(sym, amt)

    def _main_stop(self, sym: str) -> TrackedOrder | None:
        stops = [o for o in self._l(sym).stops() if o.origin == "original stop"]
        return max(stops, key=lambda o: o.remaining) if stops else None

    # ------------------------------------------------------------------ broker requests
    def _place(self, sym: str, role: Role, spec: OrderSpec, origin: str) -> TrackedOrder | None:
        led = self._l(sym)
        if role is not Role.ENTRY:
            tr = self.trades.get(sym)
            held = tr.held if tr else 0
            if not led.can_add(held, spec.qty):        # last line of defence for SPEC §6.1
                self.alert("critical", sym, f"blocked {origin}: would exceed shares held")
                return None
        decision = self._decision(sym, spec, role, origin)
        oid = self._call_broker(self.broker.place, spec)
        t = TrackedOrder(oid, role, spec, origin=origin)
        self.decisions[oid] = decision
        led.add(t)                                      # registered before any answer is handled
        self._after_call()
        return t

    def _decision(self, sym: str, spec: OrderSpec, role: Role, origin: str) -> dict:
        """The price the trader (or the app) acted on: the ask for a buy, the bid for a sell, at that moment.
        A protective stop is measured from its stop price when it fills (see _record_execution)."""
        q = self.quote(sym)
        px = None if q is None else (q.ask if spec.action is Action.BUY else q.bid)
        return {"ts": self.now(), "price": px, "mid": None if q is None else q.mid,
                "spread": None if q is None else q.spread, "role": role.value, "origin": origin}

    def _record_execution(self, sym: str, o: TrackedOrder, f, tr: Trade) -> None:
        """SPEC/journal: every fill against the price at decision time (execution quality, slippage, latency)."""
        d = self.decisions.get(o.order_id) or {}
        stop_fill = o.role is Role.STOP and o.spec.stop is not None
        ref = o.spec.stop if stop_fill else d.get("price")
        sign = 1 if f.action is Action.BUY else -1
        slip = None if ref is None else sign * (f.price - D(ref))                  # + = paid worse than decided
        dollars = None if slip is None else slip * f.qty
        latency = max(0.0, self.now() - float(d.get("ts", self.now())))
        if dollars is not None:
            if o.role is Role.ENTRY:
                tr.slip_entry += dollars
            else:
                tr.slip_exit += dollars
        tr.latency_sum += latency
        tr.fills += 1
        sess = self.clock.session(self.now())
        g = lambda x: None if x is None else str(round(D(x), 4))
        row = {"ts": self.now(), "symbol": sym, "trade_id": tr.trade_id, "role": o.role.value, "origin": o.origin,
               "action": f.action.value, "qty": f.qty, "fill": str(f.price),
               "decision": g(ref), "decision_basis": "stop price" if stop_fill else "bid/ask at decision",
               "decision_mid": g(d.get("mid")), "spread_at_decision": g(d.get("spread")),
               "slip_per_share": g(slip), "slip_dollars": g(dollars),
               "slip_r": g(slip / tr.r) if slip is not None and tr.r else None,
               "latency_s": round(latency, 3), "session": sess.value if sess else "",
               "minute_et": self.clock.to_et(self.now()).strftime("%H:%M"), "commission": str(f.commission)}
        from .journal import reg_fees
        sec, taf = reg_fees(f.action.value, f.qty, f.price, self.cfg)
        row.update({"value": str(f.price * f.qty), "sec_est": str(sec), "finra_est": str(taf)})
        self.store.execution(row)

    def execution_stats(self, since: float = 0) -> dict:
        """Average slippage and latency by role and session, from the executions table."""
        out: dict = {}
        for r in self.store.executions(since):
            if r.get("slip_per_share") is None:
                continue
            k = f"{r['role']}/{r['session']}"
            a = out.setdefault(k, {"fills": 0, "shares": 0, "slip_dollars": 0.0, "slip_cents_avg": 0.0, "latency_avg_s": 0.0})
            a["fills"] += 1
            a["shares"] += int(r["qty"])
            a["slip_dollars"] += float(r["slip_dollars"])
            a["slip_cents_avg"] += float(r["slip_per_share"]) * 100
            a["latency_avg_s"] += float(r["latency_s"])
        for a in out.values():
            a["slip_cents_avg"] = round(a["slip_cents_avg"] / a["fills"], 2)
            a["latency_avg_s"] = round(a["latency_avg_s"] / a["fills"], 3)
            a["slip_dollars"] = round(a["slip_dollars"], 2)
        return out

    def _modify(self, o: TrackedOrder, spec: OrderSpec) -> None:
        o.pending = spec
        self._call_broker(self.broker.modify, o.order_id, spec)
        self._after_call()

    def _cancel(self, o: TrackedOrder) -> None:
        o.cancel_sent = True
        self._call_broker(self.broker.cancel, o.order_id)
        self._after_call()

    def _make_executable(self, sym: str, o: TrackedOrder, qty: int | None = None) -> None:
        """SPEC §6.5 exit by modification. Method A: the stop moves so it triggers now and the limit goes
        to bid/ask. Method B: the order becomes a plain limit at bid/ask."""
        tr = self.trades[sym]
        q = self.quote(sym)
        if q is None:
            return
        px = q.bid if tr.side is Side.LONG else q.ask
        new_qty = o.spec.qty if qty is None else o.filled + qty
        method = str(self.cfg.stops.exit_method).upper()
        if method == "B":
            spec = _replace(o.spec, qty=new_qty, order_type=OrderType.LMT, limit=px, stop=None)
        else:
            trigger_now = q.ask if tr.side is Side.LONG else q.bid
            spec = _replace(o.spec, qty=new_qty, stop=trigger_now, limit=px)
        o.role = Role.EXIT
        o.origin = "exit"
        self.decisions[o.order_id] = self._decision(sym, spec, Role.EXIT, "exit (stop moved to execute now)")
        self._modify(o, spec)

    # ------------------------------------------------------------------ quotes: escalation, kill, targets
    def _on_quote(self, sym: str) -> None:
        q = self.quote(sym)
        tr = self.trades.get(sym)
        led = self._l(sym)
        if tr is None or q is None or sym in self.halted:
            return                                   # nothing executes in a halt: don't chase it
        # 6.4 escalation: a triggered stop or an exit that the market has run past gets re-priced.
        for o in led.exit_orders():
            if o.busy:
                continue
            # A stop-limit that hasn't triggered yet is left alone: re-pricing it could restart the
            # double bid/ask trigger. Once triggered (or once it is a plain limit), chase the bid/ask.
            if (o.role in (Role.EXIT, Role.FLATTEN) and o.spec.order_type is OrderType.STP_LMT
                    and not o.triggered and o.spec.stop is not None):
                # An exit made by moving the stop to "trigger now" (method A). If price has moved away
                # (it was set from an older quote), its trigger is no longer reachable: move it to the
                # current price again so the exit still executes now.
                away = (q.bid > o.spec.stop) if tr.side is Side.LONG else (q.ask < o.spec.stop)
                if away:
                    trig = q.ask if tr.side is Side.LONG else q.bid
                    px = q.bid if tr.side is Side.LONG else q.ask
                    self._modify(o, _replace(o.spec, stop=trig, limit=px))
                continue
            executing = o.triggered or (o.role is not Role.STOP and o.spec.order_type is OrderType.LMT)
            if not executing:
                continue
            px = q.bid if tr.side is Side.LONG else q.ask
            behind = (px < o.spec.limit) if tr.side is Side.LONG else (px > o.spec.limit)
            if behind:
                if str(self.cfg.stops.get("escalation_method", "modify")) == "cancel_replace":
                    tr.exit_backlog += o.remaining
                    self._cancel(o)
                else:
                    self._modify(o, _replace(o.spec, limit=px))
        if tr.held == 0:
            return
        # 3/6.6 kill on unrealized loss
        mark = q.bid if tr.side is Side.LONG else q.ask
        unreal = tr.side.sign * (mark - tr.avg) * tr.held
        kill = self.risk.limits().kill
        if not tr.kill_fired and -unreal >= kill:
            tr.kill_fired = True
            self.alert("critical", sym, f"KILL: unrealized loss {-unreal:.2f} reached {kill}: full exit")
            self.full_exit(sym, reason="kill")
            return
        # LULD: warn once each time the band moves inside the stop (the stop is never moved for it)
        bands = self._m(sym).halt_bands(self.now())
        inside = bands is not None and not bands.contains_stop(tr.side, tr.stop_price)
        u = self._u(sym)
        if inside and not u.band_warned:
            edge = bands.lower if tr.side is Side.LONG else bands.upper
            self.alert("warn", sym, f"halt band {edge} is now inside your stop {tr.stop_price}: "
                                    "a halt could trigger before the stop can fill")
        u.band_warned = inside
        # 6.8 app-triggered target
        if tr.target_price is not None and not tr.exit_all:
            hit = (q.bid >= tr.target_price) if tr.side is Side.LONG else (q.ask <= tr.target_price)
            if hit:
                size = tr.target_size
                tr.target_price = None
                tr.target_r = None
                self.alert("info", sym, "target reached")
                if size >= 1:
                    self.full_exit(sym, reason="target")
                else:
                    self.partial_exit(sym, size)

    def _set_default_target(self, tr: Trade) -> None:
        if tr.no_auto_target:
            return
        if tr.target_r is None and tr.target_price is None:
            tr.target_r = D(self.cfg.targets.default_r)
            tr.target_size = self._u(tr.symbol).target_size
        if tr.target_r is not None and tr.r:
            tr.target_price = tr.avg + tr.side.sign * tr.target_r * tr.r

    # ------------------------------------------------------------------ commands (UI / hotkeys)
    def set_level(self, sym: str, level) -> None:
        self._u(sym).trader_level = None if level is None else D(level)
        self._notify(sym)

    def preview(self, sym: str, side: Side, big: bool = False):
        m = self._m(sym)
        u = self._u(sym)
        acct = self.broker.account()
        bp = acct.buying_power
        if self.cfg.get("account", {}).get("virtual"):
            vb = self.risk.status().get("virtual_balance")
            # trade the paper account as the virtual balance, never more than the broker allows
            bp = None if vb is None or bp is None else min(D(bp), D(vb) * D(self.cfg.account.buying_power_mult))
        tr = self.trades.get(sym)
        add_to = None
        if tr is not None and tr.held > 0 and tr.side is side:
            add_to = (tr.stop_price, tr.held, tr.avg)
            big = tr.big                                 # an add uses that trade's risk amount
        p = plan_entry(cfg=self.cfg, symbol=sym, side=side, big=big, quote=m.quote, add_to=add_to,
                       trader_level=u.trader_level, ref_high=m.auto_high, ref_low=m.auto_low,
                       risk=self.risk, today=self.today(), buying_power=bp,
                       entry_pending=bool(self._l(sym).entry_orders()), guard_blocked=u.guard_block,
                       shortable_shares=self.broker.shortable_shares(sym) if side is Side.SHORT else None,
                       halt_bands=m.halt_bands(self.now()),
                       connected=self.ready and self.broker.connected)
        if isinstance(p, EntryPreview) and side is Side.SHORT and add_to is None:
            why = self.short_gate(sym, p.risk_level)
            if isinstance(why, Rejection):
                return why
            if why:
                p.warnings.append(why)
        return p

    def _gap_pct(self) -> Decimal:
        return D(self.cfg.halts.get("gap_risk_pct", "0.10"))

    def setup_tag(self, sym: str, side: Side) -> str:
        if side is Side.LONG:
            return "long"
        return "back-side short" if self._m(sym).micro.back_side else "front-side short"

    def short_gate(self, sym: str, level: Decimal):
        """SPEC §5.3 front-side short gate. Back side (after a failed test of the reference high): allowed.
        Front side: blocked, unless the latest 1-min candle is parabolic, weakness after the new HOD is
        confirmed, the risk level is at or above the reference high, and the ticker has a tick-by-tick slot.
        Returns a Rejection, a warning string, or "" (nothing to say)."""
        mode = str(self.cfg.get("gates", {}).get("front_side_short", "block"))
        m = self._m(sym)
        if mode == "off" or m.micro.back_side:
            return ""
        missing = []
        para = m.parabolic()
        if not para:
            missing.append("no parabolic 1-min candle")
        if not m.micro.weak.confirmed:
            missing.append("weakness after the new HOD not confirmed")
        rh = m.reference_high
        if rh is None or level < rh:
            missing.append(f"risk level must be at or above the reference high{'' if rh is None else f' {rh}'}")
        if not self.broker.has_tick_by_tick(sym):
            missing.append("no tick-by-tick slot on this ticker")
        if not missing:
            return f"FRONT-SIDE short allowed: {para}, weakness confirmed"
        text = "front-side short (HOD test hasn't failed): " + "; ".join(missing)
        if mode == "warn":
            return "WARNING " + text
        return Rejection(text)

    def enter(self, sym: str, side: Side, big: bool = False, setup_extra: str = ""):
        """Entry key (SPEC §5.1). Returns the EntryPreview that was sent, or a Rejection."""
        if self._l(sym).entry_orders():
            return Rejection("an entry is already pending on this ticker")
        tr = self.trades.get(sym)
        if tr is not None:
            if tr.side is not side:
                return Rejection(f"a {tr.side.value} position is open: close it before going {side.value}")
            if tr.exit_all:
                return Rejection("an exit is in progress on this ticker")
            if tr.no_auto_stop or self._main_stop(sym) is None:
                return Rejection("the position has no working stop to size an add against")
        if self.clock.session(self.now()) is Session.OVERNIGHT and not self.broker.overnight_eligible(sym):
            return Rejection("overnight: this ticker is not eligible for IBKR overnight trading")
        if sym in self.halted:
            return Rejection(f"trading is halted ({self.halted[sym]})")
        p = self.preview(sym, side, big)
        if isinstance(p, Rejection):
            self.alert("warn", sym, f"{'add' if tr else 'entry'} blocked: {p.reason}")
            self._notify(sym)
            return p
        if tr is None:
            tid = f"{sym}-{int(self.now())}-{next(self._ids)}"
            tr = Trade(tid, sym, side, p.risk_level, p.risk_level, big=big, opened_ts=self.now())
            tr.target_size = self._u(sym).target_size
            tr.setup = self.setup_tag(sym, side) + (f", {setup_extra}" if setup_extra else "")
            q0 = self._m(sym).quote
            tr.entry_cap, tr.entry_mid = p.cap, (q0.mid if q0 else None)
            self.trades[sym] = tr
        else:
            p.warnings.append(f"adding {p.shares} to {tr.held} at stop {tr.stop_price}")
        for w in p.warnings:
            if w.startswith("HALT RISK"):
                self.alert("warn", sym, w)
        self._save(tr)
        self.risk.record_costs(sym, entries=1)
        tif = TIF.IOC if str(self.cfg.get("entry", {}).get("tif", "IOC")) == "IOC" else TIF.DAY
        spec = OrderSpec(sym, side.entry_action, p.shares, OrderType.LMT, p.cap, tif=tif, outside_rth=True,
                         ref=self._ref(Role.ENTRY, tr))
        self._place(sym, Role.ENTRY, spec, "entry")
        self.store.log(self.now(), sym, "entry", {"side": side.value, "shares": p.shares, "cap": str(p.cap),
                                                  "level": str(p.risk_level), "auto": p.auto_level})
        self._u(sym).trader_level = None
        self._drive(sym)
        self._update_open_risk(sym)
        self._notify(sym)
        return p

    def full_exit(self, sym: str, reason: str = "trader") -> None:
        """A+R, kill, 100% target (SPEC §6.5)."""
        tr = self.trades.get(sym)
        if tr is None:
            return
        tr.exit_all = True
        tr.exit_reason = tr.exit_reason or reason
        tr.target_price = tr.target_r = None
        for o in self._l(sym).entry_orders():
            if not o.cancel_sent:
                self._cancel(o)
        self._save(tr)
        self._drive(sym)
        self._notify(sym)

    def flip(self, sym: str, level, big: bool | None = None) -> str | None:
        """Close the position, then enter the opposite side at `level` once the broker confirms it is flat.
        Returns an error, or None when the flip has started. The new entry is sized and checked at the moment
        it is sent, like any entry; if it is rejected the trader is alerted and stays flat."""
        tr = self.trades.get(sym)
        if tr is None or tr.held == 0:
            return "no position to flip"
        if tr.exit_all:
            return "an exit is already in progress"
        q = self.quote(sym)
        if q is None:
            return "no quote"
        level = D(level)
        new_side = Side.SHORT if tr.side is Side.LONG else Side.LONG
        if new_side is Side.SHORT and not level > q.bid:
            return "the new risk level must be above price to flip short"
        if new_side is Side.LONG and not level < q.ask:
            return "the new risk level must be below price to flip long"
        self.pending_flip[sym] = (new_side, level, tr.big if big is None else big)
        self.alert("info", sym, f"flip: closing {tr.side.value} {tr.held}, then {new_side.value} with risk level {level}")
        self.full_exit(sym, reason="flip")
        return None

    def _finish_flip(self, sym: str) -> None:
        side, level, big = self.pending_flip.pop(sym)
        self._u(sym).trader_level = level
        r = self.enter(sym, side, big)
        if isinstance(r, Rejection):
            self.alert("warn", sym, f"flip: closed, but the {side.value} entry was blocked: {r.reason}")

    def partial_exit(self, sym: str, fraction) -> str:
        """R = 1/2, Shift+R = 1/4 (SPEC §6.5). Returns what happened."""
        tr = self.trades.get(sym)
        if tr is None or tr.held == 0:
            return "no position"
        if tr.exit_all:
            return "full exit already in progress"
        n = round_half_up(tr.held * D(fraction))
        if n == 0:
            return "rounds to 0 shares: nothing done"
        if n >= tr.held:
            self.full_exit(sym, reason="partial=all")
            return "full exit"
        led = self._l(sym)
        main = self._main_stop(sym)
        if main is None or led.any_busy():
            return "orders busy: try again"
        if main.remaining < n:
            return "partial larger than the main stop's coverage"
        if main.remaining == n:
            self._make_executable(sym, main)
        else:
            self._make_executable(sym, main, qty=n)   # remaining shares get a new stop once the broker confirms
        self._notify(sym)
        return f"exiting {n}"

    def move_stop(self, sym: str, price) -> str | None:
        """Stop move (SPEC §6.3, §6.10). Tighten-only, except (trader's rule 2026-12-16) a stop may loosen to any
        level that is still at or past break-even, so the trade can never turn into a loss. Returns an error
        string, or None when sent."""
        tr = self.trades.get(sym)
        if tr is None or tr.held == 0:
            return "no position"
        price = D(price)
        q = self.quote(sym)
        if q is None:
            return "no quote"
        if price == tr.stop_price:
            return "stop is already there"
        looser = tr.side.sign * (price - tr.stop_price) < 0
        if not tr.no_auto_stop and looser and tr.side.sign * (price - tr.avg) < 0:
            return f"stops only tighten, or loosen while they stay at or past break-even ({tr.avg})"
        md = min_stop_distance(q, self.cfg)
        ok = price <= q.bid - md if tr.side is Side.LONG else price >= q.ask + md
        if not ok:
            return f"stop must be at least {md} on the protective side of price"
        main = self._main_stop(sym)
        if main is None and tr.no_auto_stop:
            tr.no_auto_stop = False                     # trader chose a level: protect the position there
            tr.stop_price = price
            self._save(tr)
            self._drive(sym)
            self._notify(sym)
            return None
        if main is None or main.busy:
            return "stop busy: try again"
        tr.stop_price = price
        tr.stop_moves.append([self.now(), str(price)])
        self._modify(main, _replace(main.spec, stop=price, limit=self._spread_limit(tr.side, price, q)))
        self._save(tr)
        self._update_open_risk(sym)
        self._notify(sym)
        return None

    def stop_to(self, sym: str, which: str) -> str | None:
        """B (break-even), 1/2/3 (R multiples), G (slide one step)."""
        tr = self.trades.get(sym)
        if tr is None or not tr.r:
            return "no position"
        if which == "BE":
            return self.move_stop(sym, tr.avg)
        if which in ("1R", "2R", "3R"):
            return self.move_stop(sym, tr.avg + tr.side.sign * int(which[0]) * tr.r)
        if which == "slide":
            return self.move_stop(sym, tr.stop_price + tr.side.sign * D(self.cfg.stops.slide_step_r) * tr.r)
        return "unknown"

    def toggle_auto_exit(self, sym: str) -> str:
        """Shift+V: turn the automatic target exit off for this trade (or back on)."""
        tr = self.trades.get(sym)
        if tr is None:
            return "no position"
        tr.no_auto_target = not tr.no_auto_target
        if tr.no_auto_target:
            tr.target_r = tr.target_price = None
            msg = "auto exit OFF for this trade: no target, the stop still protects you"
        else:
            self._set_default_target(tr)
            msg = f"auto exit ON: target {tr.target_price}"
        self._save(tr)
        self._notify(sym)
        return msg

    def set_target(self, sym: str, r_mult=None, price=None) -> None:
        tr = self.trades.get(sym)
        if tr is None:
            return
        tr.no_auto_target = False                    # setting a target by hand turns exits back on
        if r_mult is not None:
            tr.target_r = D(r_mult)
            tr.target_price = tr.avg + tr.side.sign * tr.target_r * tr.r
        elif price is not None:
            tr.target_r = None
            tr.target_price = D(price)
        tr.marked_price = tr.target_price                # the journal compares this with the R actually got
        self._notify(sym)

    def cycle_target_size(self, sym: str) -> Decimal:
        u = self._u(sym)
        order = [Decimal(1), Decimal("0.5"), Decimal("0.25")]
        u.target_size = order[(order.index(u.target_size) + 1) % 3] if u.target_size in order else Decimal(1)
        if sym in self.trades:
            self.trades[sym].target_size = u.target_size
        self._notify(sym)
        return u.target_size

    def escape(self, sym: str) -> None:
        """Esc: clear risk level, cancel an unfilled entry, clear targets, disarm conditional entries.
        Never touches stops or positions."""
        self._u(sym).trader_level = None
        self.disarm(sym, "Esc")
        if self.pending_flip.pop(sym, None):
            self.alert("info", sym, "flip cancelled: the close continues, no new entry")
        for o in self._l(sym).entry_orders():
            if not o.cancel_sent:
                self._cancel(o)
        tr = self.trades.get(sym)
        if tr:
            tr.target_price = tr.target_r = None
        self._notify(sym)

    def panic(self, sym: str | None = None) -> None:
        """Ctrl+X (one ticker) / Ctrl+Shift+X (sym=None: every ticker)."""
        syms = [sym] if sym else sorted(set(self.trades) | {s for s, l in self.ledgers.items() if l.entry_orders()})
        for s in syms:
            self._u(s).trader_level = None
            self.pending_flip.pop(s, None)
            self.disarm(s, "panic")
            self.full_exit(s, reason="panic")
            for o in self._l(s).entry_orders():
                if not o.cancel_sent:
                    self._cancel(o)
            self.alert("warn", s, "PANIC: flattening and cancelling all orders")
        self._notify(sym)

    # ------------------------------------------------------------------ conditional entries (SPEC §5.4)
    def arm(self, sym: str, side: Side, trigger, big: bool = False) -> Conditional | Rejection:
        """T, click the trigger, set the risk level, press the entry key. The risk level is the one set now
        (or the automatic level near HOD/LOD, worked out when it fires)."""
        if not self.clock.conditional_entries_allowed(self.now()):
            return Rejection("conditional entries can't be armed or fire between 20:00 and 4:00")
        trigger = D(trigger)
        m = self._m(sym)
        last = m.last if m.last is not None else (m.quote.mid if m.quote else None)
        if last is None:
            return Rejection("no price yet")
        if trigger == last:
            direction = side.sign
        else:
            direction = 1 if trigger > last else -1
        level = self._u(sym).trader_level
        if level is not None:
            if side is Side.LONG and level >= trigger:
                return Rejection(f"a long's risk level must be below the trigger {trigger}")
            if side is Side.SHORT and level <= trigger:
                return Rejection(f"a short's risk level must be above the trigger {trigger}")
        c = Conditional(next(self._cid), sym, side, big, trigger, direction, level, self.now())
        self.conditionals.setdefault(sym, []).append(c)
        self._u(sym).trader_level = None
        self.store.log(self.now(), sym, "arm", c.to_json())
        self.alert("info", sym, f"armed: {'big ' if big else ''}{side.value} when price trades "
                                f"{'above' if direction > 0 else 'below'} {trigger}"
                                f"{'' if level is None else f', risk level {level}'}")
        self._notify(sym)
        return c

    def disarm(self, sym: str, why: str = "trader") -> int:
        n = 0
        for c in self.conditionals.get(sym, []):
            if c.state == "armed":
                c.state, c.note = "cancelled", why
                n += 1
        if n:
            self.alert("info", sym, f"{n} conditional entr{'y' if n == 1 else 'ies'} disarmed ({why})")
        return n

    def _check_conditionals(self, sym: str, price: Decimal) -> None:
        lst = self.conditionals.get(sym)
        if not lst or not self.clock.conditional_entries_allowed(self.now()):
            return
        for c in lst:
            if c.state != "armed":
                continue
            if not ((c.direction > 0 and price > c.trigger) or (c.direction < 0 and price < c.trigger)):
                continue
            u = self._u(sym)
            saved = u.trader_level
            u.trader_level = c.level
            r = self.enter(sym, c.side, c.big, setup_extra="conditional")
            if isinstance(r, Rejection):
                u.trader_level = saved
                c.state, c.note = "blocked", r.reason
                self.alert("warn", sym, f"conditional entry at {c.trigger} did not fire: {r.reason}")
            else:
                c.state = "fired"
                tr = self.trades.get(sym)
                c.trade_id = tr.trade_id if tr else None
                u.trader_level = saved if saved != c.level else None
                self.alert("info", sym, f"conditional entry fired at {c.trigger}: {c.side.value} {r.shares}")
            self.store.log(self.now(), sym, "conditional", c.to_json())

    def _cancel_conditionals_overnight(self) -> None:
        """At 20:00 every conditional entry that hasn't fired is cancelled; nothing carries to the next day."""
        if self.clock.conditional_entries_allowed(self.now()):
            return
        for sym in list(self.conditionals):
            self.disarm(sym, "20:00: conditional entries end for the day")
            self.conditionals[sym] = [c for c in self.conditionals[sym] if c.state == "fired"]

    # ------------------------------------------------------------------ Position Guard (SPEC §6.9)
    def tick(self) -> None:
        if self._queue:
            self._drain()
        self._cancel_conditionals_overnight()
        for sym in set(self.ledgers) | set(self.trades) | set(self.broker.positions()):
            self.guard_check(sym)
        self._notify(None)

    def guard_check(self, sym: str) -> None:
        if not self.ready or not self.broker.connected:
            return
        u = self._u(sym)
        tr = self.trades.get(sym)
        led = self._l(sym)
        bp = self.broker.positions().get(sym)
        broker_qty = bp.qty if bp else 0
        app_qty = (tr.side.sign * tr.held) if tr else 0
        pending_entry = sum(o.worst_remaining for o in led.entry_orders())
        known = set(led.orders)
        unknown = [o for o in self.broker.open_orders() if o.spec.symbol == sym and o.order_id not in known]

        wrong_side = broker_qty != 0 and app_qty != 0 and (broker_qty > 0) != (app_qty > 0)
        too_large = abs(broker_qty) > abs(app_qty) + pending_entry or (broker_qty != 0 and app_qty == 0
                                                                        and pending_entry == 0)
        smaller = abs(broker_qty) < abs(app_qty) and not wrong_side
        problem = wrong_side or too_large or smaller or bool(unknown)
        if not problem:
            if u.guard_block and u.guard_sticky:
                return                                  # needs the trader's acknowledgement (guard_ack)
            if u.guard_block:
                self.alert("info", sym, "position guard: mismatch resolved, entries unblocked")
            u.guard_block = None
            u.guard_strikes = 0
            return
        u.guard_strikes += 1
        if u.guard_strikes == 1:
            u.guard_first_seen = self.now()
        # let in-flight broker events land first: the mismatch must survive N checks and S seconds
        if (u.guard_strikes < int(self.cfg.guard.get("confirm_checks", 2))
                or self.now() - u.guard_first_seen < float(self.cfg.guard.get("confirm_s", 1.0))):
            return
        if wrong_side or too_large:
            self._guard_flatten(sym, broker_qty, bp.avg_cost if bp else ZERO,
                                "wrong side" if wrong_side else "position larger than expected")
        elif smaller:
            reason = f"broker shows {broker_qty}, app expected {app_qty}"
            if u.guard_block != reason:
                self.alert("critical", sym, f"position guard: {reason}; entries blocked, coverage reduced")
            u.guard_block = reason
            u.guard_sticky = True
            tr.held = abs(broker_qty)                   # adopt the smaller size so stops never over-cover
            self._save(tr)
            self._drive(sym)
            if tr.held == 0:
                self._close_trade(sym)
        if unknown:
            reason = f"{len(unknown)} order(s) not placed by the app"
            if u.guard_block != reason:
                self.alert("critical", sym, f"position guard: {reason}; entries blocked until resolved")
            u.guard_block = reason

    def guard_ack(self, sym: str) -> None:
        """Trader acknowledges a Position Guard alert; entries unblock if broker and app now agree."""
        u = self._u(sym)
        u.guard_sticky = False
        u.guard_strikes = 0
        self.guard_check(sym)
        self._notify(sym)

    def _guard_flatten(self, sym: str, broker_qty: int, avg_cost: Decimal, why: str) -> None:
        u = self._u(sym)
        if u.guard_block and u.guard_block.startswith("flattening"):
            return
        u.guard_block = f"flattening: {why}"
        self.alert("critical", sym, f"position guard: {why} (broker {broker_qty}); flattening and cancelling all orders")
        side = Side.LONG if broker_qty > 0 else Side.SHORT
        old = self.trades.get(sym)
        tid = f"{sym}-guard-{int(self.now())}"
        tr = Trade(tid, sym, side, old.risk_level if old else avg_cost, old.stop_price if old else avg_cost,
                   held=abs(broker_qty), avg=avg_cost, adopted=True, exit_all=True, exit_reason="position guard",
                   realized=ZERO)
        if old:
            old.closed = True
            self._save(old)
            if old.realized < 0:
                self.risk.record_closed_trade(sym, old.realized, self.today(), self.now(), "guard")
        self.trades[sym] = tr
        self._save(tr)
        led = self._l(sym)
        for o in led.orders.values():
            if o.live and not o.cancel_sent:
                self._cancel(o)
        for o in self.broker.open_orders():
            if o.spec.symbol == sym and o.order_id not in led.orders:
                led.add(TrackedOrder(o.order_id, Role.FLATTEN, o.spec, status=o.status, filled=o.filled,
                                     origin="outside order"))
                self._cancel(led.orders[o.order_id])
        # cancelled orders stop counting once the broker confirms; then _drive sends the flatten order
        for o in led.exit_orders():
            if o.live and o.role is not Role.EXIT:
                o.role = Role.FLATTEN
        self._drive(sym)

    # ------------------------------------------------------------------ startup / reconnect
    def start_day(self) -> None:
        acct = self.broker.account()
        self.risk.start_day(self.today(), acct.net_liq)

    def reconcile(self) -> None:
        """Rebuild the ledger from the broker before allowing entries (SPEC §14 Operations)."""
        self.ready = False
        saved = self.store.open_trades()
        positions = self.broker.positions()
        open_orders = self.broker.open_orders()
        # forget ledger entries the broker no longer has
        live_ids = {o.order_id for o in open_orders}
        for led in self.ledgers.values():
            for o in led.orders.values():
                if o.live and o.order_id not in live_ids:
                    o.status = OrderStatus.CANCELLED
                    o.pending = None
                    o.cancel_sent = False
        for o in open_orders:
            parts = (o.spec.ref or "").split(":")
            sym = o.spec.symbol
            led = self._l(sym)
            if o.order_id in led.orders:
                t = led.orders[o.order_id]
                t.status, t.filled, t.spec, t.pending = o.status, o.filled, o.spec, None
                continue
            if len(parts) >= 3 and parts[0] == REF_PREFIX:
                role = Role(parts[1])
                origin = "original stop" if role is Role.STOP else role.value
                led.add(TrackedOrder(o.order_id, role, o.spec, status=o.status, filled=o.filled, origin=origin))
        for sym, bp in positions.items():
            tr = self.trades.get(sym) or saved.get(sym)
            side = Side.LONG if bp.qty > 0 else Side.SHORT
            if tr is None or tr.side is not side:
                level, orig = None, None
                for o in self._l(sym).stops():
                    level = o.spec.stop
                    parts = (o.spec.ref or "").split(":")
                    if len(parts) > 4:
                        orig = D(parts[4])
                tr = Trade(f"{sym}-adopted-{int(self.now())}", sym, side, orig or level or bp.avg_cost,
                           level or bp.avg_cost, adopted=True)
                if level is None:
                    self.alert("critical", sym, "position found with no app stop and no known risk level: "
                                                "entries blocked; set a stop or close it")
                    self._u(sym).guard_block = "unprotected position after restart"
                    self._u(sym).guard_sticky = True
                    tr.no_auto_stop = True
            tr.held = abs(bp.qty)
            tr.avg = bp.avg_cost if not tr.avg else tr.avg
            tr.r_locked = True
            if tr.r is None:
                tr.r = abs(tr.avg - tr.risk_level)
            stops = self._l(sym).stops()
            if stops:
                tr.stop_price = stops[0].spec.stop
            self.trades[sym] = tr
            self._save(tr)
        for sym in list(self.trades):
            if sym not in positions and not self._l(sym).entry_orders():
                tr = self.trades[sym]
                if tr.held:
                    self.alert("warn", sym, "app expected a position the broker does not have: closing it in the ledger")
                    tr.held = 0
                self._close_trade(sym)
        for sym in set(self.trades) | set(self.ledgers):
            self._drive(sym)
        self.ready = True
        self.alert("info", None, "reconciled with broker: entries allowed")
        self._notify(None)

    def _limit_state(self, sym: str) -> None:
        """LULD limit state: bid at the upper band or offer at the lower band. 15 s of it -> exchange pause."""
        m, u = self._m(sym), self._u(sym)
        q, hb = m.quote, m.halt_bands(self.now())
        side = None
        if q is not None and hb is not None and hb.kind == "regular":
            if q.bid >= hb.upper:
                side = "up"
            elif q.ask <= hb.lower:
                side = "down"
        if side is None:
            u.limit_since = None
            u.limit_side = None
        elif u.limit_side != side:
            u.limit_side, u.limit_since = side, self.now()
            if self.now() - u.limit_alerted < 60:            # the bid can touch the band many times: alert once a minute
                return
            u.limit_alerted = self.now()
            self.alert("warn", sym, f"LIMIT {side.upper()} at the {'upper' if side == 'up' else 'lower'} halt band: "
                                    f"a 5-minute pause follows if it holds {self.cfg.halts.get('limit_state_pause_s', 15)} s")

    # ------------------------------------------------------------------ UI snapshot
    def _patterns_snap(self, sym: str):
        if self.patterns is None:
            return None
        try:
            return self.patterns.snapshot(sym)
        except Exception:  # noqa: BLE001 - pattern stats must never break the snapshot
            log.exception("pattern snapshot failed for %s", sym)
            return None

    def snapshot(self, sym: str) -> dict:
        m = self._m(sym)
        tr = self.trades.get(sym)
        u = self._u(sym)
        led = self._l(sym)
        f = lambda x: None if x is None else float(x)
        st = self.risk.status(sym)
        hb = m.halt_bands(self.now())
        out = {"market": m.snapshot(self.cfg.charts.reversion_tiers), "ready": self.ready,
               "halt": None if hb is None else {"lower": f(hb.lower), "upper": f(hb.upper),
                                                "label": hb.pct_label, "kind": hb.kind},
               "tight_band": bool(m.luld and m.luld.tight_band()),
               "trader_level": f(u.trader_level), "target_size": float(u.target_size),
               "guard_block": u.guard_block, "risk": st, "position": None,
               "flip_pending": sym in self.pending_flip,
               "halted": self.halted.get(sym),
               "limit_state": None if not u.limit_side else {"side": u.limit_side,
                                                             "secs": round(self.now() - (u.limit_since or self.now()))},
               "trades": self.journal[-8:],
               "conditionals": [c.to_json() for c in self.conditionals.get(sym, []) if c.state in ("armed", "fired")],
               "signals": {**m.micro.snapshot(), "parabolic": m.parabolic(), "tbt": self.broker.has_tick_by_tick(sym),
                           "flow": m.flow.summary(self.now())},
               "run": m.run_info(),
               "intel": self.intel.snapshot(sym) if self.intel is not None else None,
               "patterns": self._patterns_snap(sym),
               "orders": [{"id": o.order_id, "role": o.role.value, "origin": o.origin, "qty": o.remaining,
                           "stop": f(o.spec.stop), "limit": f(o.spec.limit), "status": o.status.value,
                           "busy": o.busy} for o in led.orders.values() if o.live]}
        if tr:
            q = m.quote
            mark = (q.bid if tr.side is Side.LONG else q.ask) if q else None
            unreal = tr.side.sign * (mark - tr.avg) * tr.held if mark is not None and tr.held else ZERO
            open_r = (unreal / (tr.r * tr.held)) if tr.r and tr.held else None
            out["position"] = {
                "side": tr.side.value, "held": tr.held, "avg": f(tr.avg), "risk_level": f(tr.risk_level),
                "stop": f(tr.stop_price), "r": f(tr.r), "realized": f(tr.realized), "unrealized": f(unreal),
                "open_r": f(open_r), "target": f(tr.target_price), "target_size": float(tr.target_size),
                "exit_all": tr.exit_all, "costs": f(tr.costs), "no_auto_target": tr.no_auto_target,
                "entry_filled": tr.entry_filled, "setup": tr.setup,
                "r_lines": {f"{k}R": f(tr.avg + tr.side.sign * k * tr.r) for k in R_MULTIPLES} if tr.r else {},
                "band_risk": band_risk(tr.side, m.last if m.last is not None else tr.avg, tr.stop_price, tr.r, hb,
                                       self._gap_pct()) if tr.held else None,
            }
        sides = (Side.LONG, Side.SHORT) if not tr else (tr.side,)
        if tr and u.trader_level is not None:
            sides = (Side.LONG, Side.SHORT)               # the other side previews a flip
        for side in sides:
            if True:
                p = self.preview(sym, side)
                if isinstance(p, EntryPreview):
                    out.setdefault("previews", {})[side.value] = {
                        "add": tr is not None and tr.side is side, "level": f(p.risk_level), "cap": f(p.cap), "shares": p.shares,
                        "risk": f(p.risk_dollars), "auto": p.auto_level, "warnings": p.warnings,
                        "band_risk": band_risk(side, p.cap, p.risk_level, p.per_share, hb, self._gap_pct()),
                        "r_lines": {k: f(v) for k, v in p.r_lines.items()}}
                else:
                    out.setdefault("previews", {})[side.value] = {"rejected": p.reason}
        return out


# ====================================================================== small helpers
def journal_extra(tr: Trade, exit_avg, net: Decimal) -> dict:
    """SPEC §12: setup tag, stop moves, slippage, costs and outcome labels for the journal."""
    shares = tr.entry_filled or 0
    risk_dollars = (tr.r or ZERO) * shares
    r_mult = (tr.realized / risk_dollars) if risk_dollars else None
    slip_mid = None if tr.entry_mid is None or not shares else tr.side.sign * (tr.avg - tr.entry_mid)
    label = "scratch" if r_mult is None or abs(r_mult) < Decimal("0.1") else ("win" if r_mult > 0 else "loss")
    f = lambda x: None if x is None else str(round(x, 4))
    marked_r = (tr.side.sign * (tr.marked_price - tr.avg) / tr.r) if tr.marked_price is not None and tr.r else None
    return {"trade_id": tr.trade_id, "setup": tr.setup, "opened_ts": tr.opened_ts, "big": tr.big,
            "marked_r": f(marked_r), "marked_price": f(tr.marked_price),
            "stop_moves": tr.stop_moves, "final_stop": str(tr.stop_price),
            "entry_cap": f(tr.entry_cap), "entry_mid": f(tr.entry_mid), "slippage_vs_mid": f(slip_mid),
            "r_multiple": f(r_mult), "mfe_r": f(tr.mfe / tr.r) if tr.r else None,
            "mae_r": f(tr.mae / tr.r) if tr.r else None, "outcome": label,
            "net_r": f(net / risk_dollars) if risk_dollars else None,
            "slip_entry": f(tr.slip_entry), "slip_exit": f(tr.slip_exit), "slip_total": f(tr.slip_entry + tr.slip_exit),
            "slip_r": f((tr.slip_entry + tr.slip_exit) / risk_dollars) if risk_dollars else None,
            "latency_avg_s": round(tr.latency_sum / tr.fills, 3) if tr.fills else None}



def _replace(spec: OrderSpec, **kw) -> OrderSpec:
    d = dict(spec.__dict__)
    d.update(kw)
    return OrderSpec(**d)


def _same(a: OrderSpec, b: OrderSpec) -> bool:
    return (a.qty, a.order_type, a.limit, a.stop) == (b.qty, b.order_type, b.limit, b.stop)
