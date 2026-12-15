"""Coverage ledger (SPEC §6.1, §6.7): which order covers which shares, and where each came from.

The Order Safety Invariant is enforced here: `can_add` answers whether more exit quantity may be put on
the book. While a request is in flight, the ledger counts the *larger* of the old and new quantity, so a
modification that the broker hasn't confirmed can never be used to justify adding coverage.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from ..models import ZERO, OrderSpec, OrderStatus, Role


@dataclass
class TrackedOrder:
    order_id: int
    role: Role
    spec: OrderSpec                       # last spec the broker confirmed (or the original, before ack)
    status: OrderStatus = OrderStatus.PENDING_SUBMIT
    filled: int = 0
    pending: OrderSpec | None = None      # modification sent, not yet confirmed
    cancel_sent: bool = False
    origin: str = ""                      # "original stop", "tranche 1/2 @ BE", "exit", ...
    triggered: bool = False

    @property
    def live(self) -> bool:
        return self.status.live

    @property
    def remaining(self) -> int:
        return max(0, self.spec.qty - self.filled)

    @property
    def worst_remaining(self) -> int:
        """Exit quantity this order could still execute, counting an unconfirmed modify at its larger size."""
        if not self.live:
            return 0
        q = self.spec.qty
        if self.pending is not None:
            q = max(q, self.pending.qty)
        return max(0, q - self.filled)

    @property
    def busy(self) -> bool:
        return self.pending is not None or self.cancel_sent or self.status is OrderStatus.PENDING_SUBMIT


@dataclass
class SymbolLedger:
    symbol: str
    orders: dict[int, TrackedOrder] = field(default_factory=dict)

    def add(self, t: TrackedOrder) -> None:
        self.orders[t.order_id] = t

    def exit_orders(self, live_only: bool = True) -> list[TrackedOrder]:
        return [o for o in self.orders.values()
                if o.role is not Role.ENTRY and (o.live or not live_only)]

    def entry_orders(self) -> list[TrackedOrder]:
        return [o for o in self.orders.values() if o.role is Role.ENTRY and o.live]

    def stops(self) -> list[TrackedOrder]:
        return [o for o in self.orders.values() if o.role is Role.STOP and o.live]

    def covered_worst(self) -> int:
        return sum(o.worst_remaining for o in self.exit_orders())

    def can_add(self, held: int, qty: int) -> bool:
        """SPEC §6.1: total live exit quantity must never exceed shares held."""
        return self.covered_worst() + qty <= held

    def any_busy(self) -> bool:
        return any(o.busy for o in self.exit_orders())

    def open_risk(self, side_sign: int, avg: Decimal, held: int, fallback_level: Decimal | None) -> Decimal:
        """Shares x distance from average entry to the stop on the losing side, min 0 (SPEC §3)."""
        risk = ZERO
        covered = 0
        for o in self.exit_orders():
            if o.role is Role.STOP and o.spec.stop is not None:
                q = o.remaining
                covered += q
                risk += q * max(ZERO, side_sign * (avg - o.spec.stop))
        if fallback_level is not None and held > covered:
            risk += (held - covered) * max(ZERO, side_sign * (avg - fallback_level))
        return risk
