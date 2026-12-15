"""Session clock (SPEC §2). All times are US/Eastern."""
from __future__ import annotations

import datetime as dt
import enum
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


class Session(str, enum.Enum):
    PRE = "pre"
    REGULAR = "regular"
    AFTER = "after"
    OVERNIGHT = "overnight"


def _t(s: str) -> dt.time:
    h, m = s.split(":")
    return dt.time(int(h), int(m))


class SessionClock:
    def __init__(self, cfg):
        s = cfg.sessions
        self.pre = _t(s.premarket_start)
        self.reg = _t(s.regular_start)
        self.reg_end = _t(s.regular_end)
        self.ah_end = _t(s.afterhours_end)

    @staticmethod
    def to_et(ts: float | dt.datetime) -> dt.datetime:
        if isinstance(ts, dt.datetime):
            return ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)
        return dt.datetime.fromtimestamp(ts, ET)

    def session(self, ts) -> Session:
        t = self.to_et(ts).time()
        if self.pre <= t < self.reg:
            return Session.PRE
        if self.reg <= t < self.reg_end:
            return Session.REGULAR
        if self.reg_end <= t < self.ah_end:
            return Session.AFTER
        return Session.OVERNIGHT

    def session_anchor(self, ts) -> dt.datetime:
        """Start time of the session containing ts. VWAP re-anchors here (4:00, 9:30, 16:00, 20:00)."""
        d = self.to_et(ts)
        s = self.session(d)
        start = {Session.PRE: self.pre, Session.REGULAR: self.reg,
                 Session.AFTER: self.reg_end, Session.OVERNIGHT: self.ah_end}[s]
        day = d.date()
        if s is Session.OVERNIGHT and d.time() < self.pre:
            day = day - dt.timedelta(days=1)   # 00:00-04:00 belongs to the session that began at 20:00 yesterday
        return dt.datetime.combine(day, start, ET)

    def risk_day(self, ts) -> dt.date:
        """Lockouts and loss counters reset at midnight ET (SPEC §3)."""
        return self.to_et(ts).date()

    def conditional_entries_allowed(self, ts) -> bool:
        return self.session(ts) is not Session.OVERNIGHT
