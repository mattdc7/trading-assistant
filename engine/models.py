"""Shared value types."""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal

CENT = Decimal("0.01")
ZERO = Decimal("0")


def D(x) -> Decimal:
    """Exact Decimal from int/str/float/Decimal (floats go through str)."""
    if isinstance(x, Decimal):
        return x
    if isinstance(x, float):
        return Decimal(str(x))
    return Decimal(x)


def floor_cent(x: Decimal) -> Decimal:
    """Dollar amounts are rounded down to the cent (SPEC §3)."""
    return x.quantize(CENT, rounding=ROUND_DOWN)


class Side(str, enum.Enum):
    LONG = "long"
    SHORT = "short"

    @property
    def sign(self) -> int:
        return 1 if self is Side.LONG else -1

    @property
    def entry_action(self) -> "Action":
        return Action.BUY if self is Side.LONG else Action.SELL

    @property
    def exit_action(self) -> "Action":
        return Action.SELL if self is Side.LONG else Action.BUY


class Action(str, enum.Enum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def sign(self) -> int:
        return 1 if self is Action.BUY else -1


class OrderType(str, enum.Enum):
    LMT = "LMT"
    STP_LMT = "STP LMT"


class TIF(str, enum.Enum):
    IOC = "IOC"
    DAY = "DAY"
    GTC = "GTC"


class Role(str, enum.Enum):
    ENTRY = "entry"
    STOP = "stop"          # protective stop (original or tranche)
    EXIT = "exit"          # a stop converted to an immediate exit, or a fallback exit order
    FLATTEN = "flatten"    # Position Guard / panic flatten


class OrderStatus(str, enum.Enum):
    PENDING_SUBMIT = "pending_submit"
    WORKING = "working"
    TRIGGERED = "triggered"      # stop-limit has triggered, limit is working
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"

    @property
    def live(self) -> bool:
        return self in (OrderStatus.PENDING_SUBMIT, OrderStatus.WORKING, OrderStatus.TRIGGERED)


@dataclass(frozen=True)
class Quote:
    bid: Decimal
    ask: Decimal
    ts: float = 0.0
    bid_size: int = 0          # shares at the bid/ask (for the per-second quote imbalance, SPEC §9)
    ask_size: int = 0

    @property
    def spread(self) -> Decimal:
        return max(ZERO, self.ask - self.bid)

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2


@dataclass
class OrderSpec:
    """What the app asks the broker for."""
    symbol: str
    action: Action
    qty: int
    order_type: OrderType
    limit: Decimal
    stop: Decimal | None = None
    tif: TIF = TIF.DAY
    outside_rth: bool = True
    ref: str = ""              # orderRef tag, used to re-adopt orders after a restart


@dataclass
class BrokerOrder:
    """Broker's view of an order (what open-order reports contain)."""
    order_id: int
    spec: OrderSpec
    status: OrderStatus = OrderStatus.PENDING_SUBMIT
    filled: int = 0
    avg_fill: Decimal = ZERO

    @property
    def remaining(self) -> int:
        return self.spec.qty - self.filled


@dataclass
class Fill:
    order_id: int
    symbol: str
    action: Action
    qty: int
    price: Decimal
    ts: float = 0.0
    commission: Decimal = ZERO


@dataclass
class Alert:
    level: str      # info | warn | critical
    symbol: str | None
    text: str
    ts: float = 0.0


@dataclass
class Rejection:
    reason: str

    def __bool__(self) -> bool:  # a Rejection is falsy, so `if not result:` reads naturally
        return False


@dataclass
class EntryPreview:
    side: Side
    risk_level: Decimal
    cap: Decimal
    shares: int
    risk_dollars: Decimal
    per_share: Decimal
    size_reduced: bool = False
    auto_level: bool = False
    r_lines: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
