"""Alpaca market data (SPEC §11, §12): history backfill, news (Benzinga content) and a fallback movers scanner.

Free Basic plan: history since 2016, full consolidated data once older than 15 minutes, 200 calls/minute.
Needs an Alpaca account (paper is enough). Keys come from the environment, never from the repo:
    APCA_API_KEY_ID, APCA_API_SECRET_KEY
Without keys every call returns nothing and the app carries on with IBKR alone.
[VERIFY delisted-ticker coverage and news terms, SPEC §16 test 11]
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable

log = logging.getLogger(__name__)

DATA = "https://data.alpaca.markets"
TRADING = "https://paper-api.alpaca.markets"


def _http_get(url: str, headers: dict, timeout: float = 15.0) -> dict:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:          # noqa: S310 - fixed https host
        return json.loads(r.read().decode())


class AlpacaData:
    def __init__(self, key: str | None = None, secret: str | None = None, per_minute: int = 190,
                 fetch: Callable[[str, dict], dict] | None = None):
        self.key = key if key is not None else os.environ.get("APCA_API_KEY_ID")
        self.secret = secret if secret is not None else os.environ.get("APCA_API_SECRET_KEY")
        self.fetch = fetch or _http_get
        self.per_minute = per_minute
        self._calls: list[float] = []
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.key and self.secret)

    def _get(self, path: str, params: dict) -> dict:
        if not self.enabled:
            return {}
        with self._lock:                                  # stay under the plan's calls per minute
            now = time.time()
            self._calls = [t for t in self._calls if now - t < 60]
            if len(self._calls) >= self.per_minute:
                time.sleep(max(0.0, 60 - (now - self._calls[0])))
            self._calls.append(time.time())
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        return self.fetch(f"{DATA}{path}?{q}", {"APCA-API-KEY-ID": self.key, "APCA-API-SECRET-KEY": self.secret})

    # ------------------------------------------------------------------ history
    def bars(self, symbol: str, start: dt.datetime, end: dt.datetime, timeframe: str = "1Min") -> list[tuple]:
        """[(epoch, o, h, l, c, v)] with extended hours (SIP feed; the free plan serves it once 15 min old)."""
        out, token = [], None
        while True:
            d = self._get(f"/v2/stocks/{symbol}/bars", {"timeframe": timeframe, "start": start.isoformat(),
                                                         "end": end.isoformat(), "limit": 10000, "adjustment": "split",
                                                         "feed": "sip", "page_token": token})
            for b in d.get("bars") or []:
                t = dt.datetime.fromisoformat(b["t"].replace("Z", "+00:00")).timestamp()
                out.append((int(t), b["o"], b["h"], b["l"], b["c"], int(b["v"])))
            token = d.get("next_page_token")
            if not token:
                return out

    # ------------------------------------------------------------------ news
    def news(self, symbols: list[str], start: dt.datetime | None = None, limit: int = 50) -> list[dict]:
        """[{id, headline, summary, created_at, symbols, source, url}] newest first."""
        d = self._get("/v1beta1/news", {"symbols": ",".join(symbols), "limit": limit, "sort": "desc",
                                        "start": start.isoformat() if start else None})
        return list(d.get("news") or [])

    # ------------------------------------------------------------------ fallback scanner
    def top_gainers(self, top: int = 50) -> list[tuple[str, float, float]]:
        """[(symbol, last, pct)] from Alpaca's movers screener (fallback when the IBKR scanner fails)."""
        d = self._get("/v1beta1/screener/stocks/movers", {"top": top})
        return [(g["symbol"], float(g["price"]), float(g["percent_change"]) / 100) for g in d.get("gainers") or []]


    def assets(self) -> list[str]:
        """Every active, tradable US stock symbol (Alpaca's trading API; paper keys work)."""
        if not self.enabled:
            return []
        d = self.fetch(f"{TRADING}/v2/assets?status=active&asset_class=us_equity",
                       {"APCA-API-KEY-ID": self.key, "APCA-API-SECRET-KEY": self.secret})
        rows = d if isinstance(d, list) else []
        return [a["symbol"] for a in rows if a.get("tradable") and str(a.get("symbol", "")).isalpha()]

    def daily_bars(self, symbols: list[str], days: int = 5) -> dict[str, list[dict]]:
        """{symbol: [{o,h,l,c,v}, ...]} oldest first, SIP feed (15 minutes old on the free plan)."""
        end = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=16)
        start = end - dt.timedelta(days=days + 4)
        out: dict[str, list[dict]] = {}
        token = None
        while True:
            d = self._get("/v2/stocks/bars", {"symbols": ",".join(symbols), "timeframe": "1Day", "start": start.isoformat(),
                                              "end": end.isoformat(), "limit": 10000, "adjustment": "split",
                                              "feed": "sip", "page_token": token})
            for sym, bs in (d.get("bars") or {}).items():
                out.setdefault(sym, []).extend(bs)
            token = d.get("next_page_token")
            if not token:
                return out


class AlpacaScanner:
    """Same interface as the IBKR scanner for the mover tracker: poll() -> [ScanRow]."""

    def __init__(self, alpaca: AlpacaData):
        self.alpaca = alpaca
        self.rows: list = []

    def refresh(self) -> None:
        from decimal import Decimal

        from .movers import ScanRow
        rows = []
        for sym, last, pct in self.alpaca.top_gainers():
            if pct > -1:
                pc = Decimal(str(round(last / (1 + pct), 4)))
                rows.append(ScanRow(sym, Decimal(str(last)), pc))
        self.rows = rows

    def poll(self) -> list:
        return list(self.rows)


def backfill(alpaca: AlpacaData, writer, symbols: list[str], day: dt.date, tz) -> int:
    """Next-day backfill (SPEC §12): the full extended-hours 1-min day for each of yesterday's movers.
    Writes to hist_bars (source alpaca). Returns how many bars were stored."""
    if not alpaca.enabled:
        return 0
    start = dt.datetime.combine(day, dt.time(4, 0), tz)
    end = dt.datetime.combine(day, dt.time(20, 0), tz)
    n = 0
    for s in symbols:
        try:
            for t, o, h, l, c, v in alpaca.bars(s, start, end):
                writer.put("INSERT OR REPLACE INTO hist_bars VALUES (?,?,?,?,?,?,?,?,?)", (s, "1m", t, o, h, l, c, v, "alpaca"))
                n += 1
        except Exception:  # noqa: BLE001 - one ticker failing must not stop the others
            log.exception("alpaca backfill failed for %s", s)
    return n
