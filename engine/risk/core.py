"""Risk Engine core (SPEC §3). Pure logic plus SQLite persistence.

Rules implemented here:
- limits are fixed percentages of the sizing balance, rounded down to the cent
- sizing balance follows the $2,000 floor / $3,000 high-water / $250 step-down table
- per-ticker and daily loss counters add gross losses only (wins never offset)
- open-risk budget checks with downsizing, and rejection when even 1 share doesn't fit
- lockouts reset at midnight ET and can't be overridden in-app
- every change is written to disk; a restart restores everything
"""
from __future__ import annotations

import datetime as dt
import json
import math
import sqlite3
from dataclasses import asdict, dataclass, field
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

from ..models import ZERO, D, Rejection, floor_cent


# ---------------------------------------------------------------- sizing balance
def sizing_balance(net_liq: Decimal, reached_high: bool, cfg) -> tuple[Decimal, bool]:
    """Returns (sizing balance, reached_high after this update). SPEC §3 'Sizing balance'."""
    r = cfg.risk
    floor_b, high, step = D(r.floor_balance), D(r.high_water_trigger), D(r.step)
    net_liq = D(net_liq)
    if net_liq >= high:
        return floor_cent(net_liq), True
    if net_liq < floor_b:
        return floor_cent(net_liq), reached_high
    if not reached_high:
        return floor_b, False
    # step-down / step-up table between floor and high-water mark
    steps = ((net_liq - floor_b) / step).to_integral_value(rounding=ROUND_DOWN)
    return floor_b + steps * step, True


@dataclass(frozen=True)
class Limits:
    sizing_balance: Decimal
    daily_max_loss: Decimal
    ticker_max_loss: Decimal
    normal_risk: Decimal
    big_risk: Decimal
    kill: Decimal

    @classmethod
    def from_balance(cls, bal: Decimal, cfg) -> "Limits":
        p = cfg.risk.pct
        return cls(
            sizing_balance=bal,
            daily_max_loss=floor_cent(bal * D(p.daily_max_loss)),
            ticker_max_loss=floor_cent(bal * D(p.ticker_daily_max_loss)),
            normal_risk=floor_cent(bal * D(p.normal_trade_risk)),
            big_risk=floor_cent(bal * D(p.big_trade_risk)),
            kill=floor_cent(bal * D(p.per_trade_kill)),
        )


@dataclass
class CostLine:
    commissions: str = "0"
    reg_fees: str = "0"
    borrow_fees: str = "0"
    entries: int = 0
    exits: int = 0


@dataclass
class RiskState:
    day: str | None = None                  # ET date the counters belong to
    balance_day: str | None = None          # ET date the sizing balance was set for
    sizing_balance: str = "2000.00"
    reached_high: bool = False
    daily_loss: str = "0"
    ticker_loss: dict = field(default_factory=dict)      # symbol -> str
    locked_tickers: list = field(default_factory=list)
    daily_locked: bool = False
    open_risk: dict = field(default_factory=dict)        # symbol -> str
    attempts: dict = field(default_factory=dict)         # symbol -> int (journal only)
    costs: dict = field(default_factory=dict)            # symbol -> CostLine dict
    loss_log: list = field(default_factory=list)         # [ts, symbol, amount, source]
    virtual_balance: str | None = None      # trader 2026-12-18: the paper account is traded as a $2,000 one
    day_net: str = "0"                      # today's closed-trade results minus today's costs


class RiskStore:
    """SQLite (WAL) key/value store; the whole state is one JSON row written on every change."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS risk_state (id INTEGER PRIMARY KEY CHECK (id = 1), body TEXT NOT NULL)")

    def load(self) -> RiskState | None:
        row = self.db.execute("SELECT body FROM risk_state WHERE id = 1").fetchone()
        if row is None:
            return None
        return RiskState(**json.loads(row[0]))      # raises on corrupt state -> caller fails closed

    def save(self, st: RiskState) -> None:
        self.db.execute("INSERT INTO risk_state (id, body) VALUES (1, ?) "
                        "ON CONFLICT(id) DO UPDATE SET body = excluded.body", (json.dumps(asdict(st)),))


class RiskEngine:
    def __init__(self, cfg, store: RiskStore | None = None):
        self.cfg = cfg
        self.store = store or RiskStore(cfg.risk.state_db)
        self.healthy = True
        try:
            loaded = self.store.load()
        except Exception:                           # unreadable state: fail closed (SPEC §3 Robustness)
            loaded = None
            self.healthy = False
        self.st = loaded or RiskState(sizing_balance=str(D(cfg.risk.starting_sizing_balance)))
        if self.virtual and self.st.virtual_balance is None and self.healthy:
            self.st.virtual_balance = str(D(cfg.account.virtual_start))
            loaded = None
        if loaded is None and self.healthy:
            self._save()

    @property
    def virtual(self) -> bool:
        acct = self.cfg.get("account") if hasattr(self.cfg, "get") else None
        return bool(acct and acct.get("virtual"))

    # ------------------------------------------------------------ helpers
    def _save(self) -> None:
        self.store.save(self.st)

    @property
    def limits(self) -> Limits:
        return Limits.from_balance(D(self.st.sizing_balance), self.cfg)

    def _roll(self, today: dt.date) -> None:
        """Counters and lockouts reset at midnight ET."""
        if self.st.day != today.isoformat():
            self.st.day = today.isoformat()
            self.st.daily_loss = "0"
            self.st.ticker_loss = {}
            self.st.locked_tickers = []
            self.st.daily_locked = False
            self.st.attempts = {}
            self.st.costs = {}
            self.st.loss_log = []
            self.st.day_net = "0"
            self._save()

    # ------------------------------------------------------------ day start
    def start_day(self, today: dt.date, net_liq_prev_close: Decimal) -> Limits:
        """Set the sizing balance once per trading day from the previous close's net liquidation value."""
        self._roll(today)
        if self.st.balance_day != today.isoformat():
            if self.virtual:
                net_liq_prev_close = D(self.st.virtual_balance)      # never the broker's (paper) balance
            bal, reached = sizing_balance(D(net_liq_prev_close), self.st.reached_high, self.cfg)
            self.st.sizing_balance = str(bal)
            self.st.reached_high = reached
            self.st.balance_day = today.isoformat()
            self._save()
        return self.limits

    # ------------------------------------------------------------ queries
    def ticker_loss(self, symbol: str) -> Decimal:
        return D(self.st.ticker_loss.get(symbol, "0"))

    def daily_loss(self) -> Decimal:
        return D(self.st.daily_loss)

    def is_locked(self, symbol: str | None = None) -> bool:
        return self.st.daily_locked or (symbol is not None and symbol in self.st.locked_tickers)

    def open_risk(self, symbol: str | None = None) -> Decimal:
        if symbol is not None:
            return D(self.st.open_risk.get(symbol, "0"))
        return sum((D(v) for v in self.st.open_risk.values()), ZERO)

    def ticker_remaining(self, symbol: str) -> Decimal:
        return self.limits.ticker_max_loss - self.ticker_loss(symbol) - self.open_risk(symbol)

    def daily_remaining(self) -> Decimal:
        return self.limits.daily_max_loss - self.daily_loss() - self.open_risk()

    # ------------------------------------------------------------ entry check
    def check_entry(self, symbol: str, per_share_risk: Decimal, big: bool, today: dt.date,
                    risk_cap: Decimal | None = None):
        """Returns (shares, size_reduced, trade_risk_dollars) or a Rejection.

        per_share_risk is |entry cap - risk level| (SPEC §4); sizing at the cap keeps the worst fill in budget.
        risk_cap lowers the trade's risk amount; adds to a position use it for the part of the trade's risk
        not already used by the shares held.
        """
        self._roll(today)
        if not self.healthy:
            return Rejection("risk state could not be loaded: entries blocked (fail closed)")
        if self.st.balance_day is None:
            return Rejection("sizing balance not set for today")
        if self.st.daily_locked:
            return Rejection("daily max loss reached: live trading locked for the day")
        if symbol in self.st.locked_tickers:
            return Rejection(f"{symbol} locked for the day (per-ticker max loss)")
        ps = D(per_share_risk)
        if ps <= 0:
            return Rejection("risk per share must be positive")
        lim = self.limits
        trade_risk = lim.big_risk if big else lim.normal_risk
        if risk_cap is not None:
            trade_risk = min(trade_risk, max(ZERO, D(risk_cap)))
        want = math.floor(trade_risk / ps)
        budget = min(trade_risk, self.ticker_remaining(symbol), self.daily_remaining())
        shares = max(0, min(want, math.floor(budget / ps))) if budget > 0 else 0
        if shares < 1:
            if want < 1:
                return Rejection("shares come out below 1")
            return Rejection("even 1 share does not fit the remaining loss budget")
        return shares, shares < want, ps * shares

    # ------------------------------------------------------------ updates
    def set_open_risk(self, symbol: str, amount: Decimal) -> None:
        amount = max(ZERO, D(amount))
        if amount == 0:
            self.st.open_risk.pop(symbol, None)
        else:
            self.st.open_risk[symbol] = str(amount)
        self._save()

    def record_closed_trade(self, symbol: str, net_result: Decimal, today: dt.date,
                            ts: float = 0.0, source: str = "app") -> None:
        """Net result of one closed trade, slippage included, commissions/fees excluded.
        Only losses count; wins never offset losses (SPEC §3 Loss counters)."""
        self._roll(today)
        net_result = D(net_result)
        self.st.day_net = str(D(self.st.day_net) + net_result)
        if self.virtual:
            self.st.virtual_balance = str(D(self.st.virtual_balance) + net_result)
        if net_result >= 0:
            self._save()
            return
        loss = -net_result
        self.st.ticker_loss[symbol] = str(self.ticker_loss(symbol) + loss)
        self.st.daily_loss = str(self.daily_loss() + loss)
        self.st.loss_log.append([ts, symbol, str(loss), source])
        lim = self.limits
        if self.ticker_loss(symbol) >= lim.ticker_max_loss and symbol not in self.st.locked_tickers:
            self.st.locked_tickers.append(symbol)
        if self.daily_loss() >= lim.daily_max_loss:
            self.st.daily_locked = True
        self._save()

    def record_costs(self, symbol: str, commissions=ZERO, reg_fees=ZERO, borrow_fees=ZERO,
                     entries: int = 0, exits: int = 0) -> None:
        c = CostLine(**self.st.costs.get(symbol, {}))
        c.commissions = str(D(c.commissions) + D(commissions))
        c.reg_fees = str(D(c.reg_fees) + D(reg_fees))
        c.borrow_fees = str(D(c.borrow_fees) + D(borrow_fees))
        c.entries += entries
        if entries:
            self.st.attempts[symbol] = self.st.attempts.get(symbol, 0) + entries   # journal only
        c.exits += exits
        self.st.costs[symbol] = asdict(c)
        spent = D(commissions) + D(reg_fees) + D(borrow_fees)
        if spent:
            self.st.day_net = str(D(self.st.day_net) - spent)
            if self.virtual:
                self.st.virtual_balance = str(D(self.st.virtual_balance) - spent)
        self._save()

    def status(self, symbol: str | None = None) -> dict:
        lim = self.limits
        out = {
            "healthy": self.healthy,
            "day": self.st.day,
            "sizing_balance": str(lim.sizing_balance),
            "limits": {k: str(v) for k, v in asdict(lim).items()},
            "daily_loss": str(self.daily_loss()),
            "daily_remaining": str(lim.daily_max_loss - self.daily_loss()),
            "daily_locked": self.st.daily_locked,
            "locked_tickers": list(self.st.locked_tickers),
            "virtual": self.virtual,
            "virtual_balance": self.st.virtual_balance,
            "day_net": self.st.day_net,
        }
        if symbol:
            out["ticker_loss"] = str(self.ticker_loss(symbol))
            out["ticker_remaining"] = str(lim.ticker_max_loss - self.ticker_loss(symbol))
            out["ticker_locked"] = symbol in self.st.locked_tickers
        return out
