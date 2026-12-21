"""Swappable broker adapter interface (SPEC §13 'Plan').

Requests return immediately with an order id; the broker's answers arrive later as events through
the callback given to `set_listener`. The engine never assumes a request worked until an event says so.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable

from ..models import BrokerOrder, Fill, OrderSpec, Quote


# ---------------------------------------------------------------- events
@dataclass
class OrderUpdate:
    order: BrokerOrder              # snapshot after the change


@dataclass
class FillEvent:
    fill: Fill


@dataclass
class OrderError:
    order_id: int
    request: str                    # place | modify | cancel
    message: str


@dataclass
class HaltEvent:
    symbol: str
    halted: bool
    reason: str = ""


@dataclass
class CommissionEvent:
    symbol: str
    amount: Decimal


@dataclass
class QuoteEvent:
    symbol: str
    quote: Quote


@dataclass
class TradeEvent:
    symbol: str
    ts: float
    price: Decimal
    size: int


@dataclass
class ConnectionEvent:
    connected: bool


@dataclass
class BrokerPosition:
    symbol: str
    qty: int                        # signed: + long, - short
    avg_cost: Decimal


@dataclass
class AccountSnapshot:
    buying_power: Decimal
    net_liq: Decimal
    accounts: list = field(default_factory=list)


Listener = Callable[[object], None]


class BrokerAdapter(ABC):
    @abstractmethod
    def set_listener(self, fn: Listener) -> None: ...

    @property
    @abstractmethod
    def connected(self) -> bool: ...

    @abstractmethod
    def place(self, spec: OrderSpec) -> int: ...

    @abstractmethod
    def modify(self, order_id: int, spec: OrderSpec) -> None: ...

    @abstractmethod
    def cancel(self, order_id: int) -> None: ...

    @abstractmethod
    def positions(self) -> dict[str, BrokerPosition]: ...

    @abstractmethod
    def open_orders(self) -> list[BrokerOrder]: ...

    @abstractmethod
    def account(self) -> AccountSnapshot: ...

    @abstractmethod
    def shortable_shares(self, symbol: str) -> int | None: ...

    # Level 2 (optional): [(price, size, source)] best first on each side, or None when not available.
    def subscribe_depth(self, symbol: str) -> None:
        return None

    def unsubscribe_depth(self, symbol: str) -> None:
        return None

    def depth(self, symbol: str):
        return None

    async def intraday_history(self, symbol: str) -> list:
        """Today's 1-minute bars, extended hours included: [(start_ts, o, h, l, c, volume)]."""
        return []

    async def multiday_history(self, symbol: str, days: int = 5) -> list[dict]:
        """5-min bars of the last `days` days before today, extended hours included: [{time, open, ...}]."""
        return []

    async def prev_day_1m(self, symbol: str) -> list[dict]:
        """1-min bars of the previous trading day, extended hours included: [{time, open, ...}]."""
        return []

    async def recent_5s(self, symbol: str) -> list:
        """The last hour of 5-second bars: [(start_ts, o, h, l, c, volume)]."""
        return []

    async def daily_history(self, symbol: str) -> list[dict]:
        """Daily bars before today: [{time, open, high, low, close, volume}] (time = ET midnight, epoch s)."""
        return []

    def overnight_eligible(self, symbol: str) -> bool:      # SPEC §5.4a
        return False

    # Tick-by-tick slots (SPEC §9). A broker that streams every trade (the simulator) has a slot for all.
    def has_tick_by_tick(self, symbol: str) -> bool:
        return True

    def set_tick_by_tick(self, symbols) -> None:
        return None
