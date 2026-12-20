"""Tick-by-tick slot manager (SPEC §9).

IBKR limits how many tickers can stream tick-by-tick at once [VERIFY the number for this account, §16 test 7].
Slots go first to open positions, then the focused ticker(s), then other watched tickers (biggest movers first).
A ticker without a slot cannot use the front-side short exception (§5.3).
"""
from __future__ import annotations


def assign(limit: int, positions, focused, others) -> list[str]:
    """Symbols that get a slot, in priority order. Each argument is an ordered iterable of symbols."""
    out: list[str] = []
    for group in (positions, focused, others):
        for s in group:
            if len(out) >= limit:
                return out
            if s not in out:
                out.append(s)
    return out


class SlotManager:
    def __init__(self, broker, limit: int):
        self.broker = broker
        self.limit = int(limit)
        self.assigned: list[str] = []

    def update(self, positions, focused, others) -> tuple[list[str], list[str]]:
        """Re-assign slots; returns (added, removed)."""
        want = assign(self.limit, positions, focused, others)
        added = [s for s in want if s not in self.assigned]
        removed = [s for s in self.assigned if s not in want]
        if added or removed:
            setter = getattr(self.broker, "set_tick_by_tick", None)
            if setter is not None:
                setter(want)
        self.assigned = want
        return added, removed
