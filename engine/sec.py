"""SEC EDGAR: filings, shares outstanding, dilution risk scorer and new-filing alerts (SPEC §11, §12).

Source: SEC EDGAR, free. The SEC asks every client to declare who it is in the User-Agent (a name and an
email) and to stay under 10 requests a second. Set `sec.user_agent` in config/local.yaml (not committed);
until it is set, nothing here calls the SEC.

Timing: a filing appears in the submissions API within about a second of the SEC accepting it, so alerts lag by
our polling interval (`sec.poll_s`). EDGAR accepts filings about 6:00-22:00 ET on business days. A press
release can come out before its filing.

The dilution score is an estimate from filing types and filing text (keyword and number matching), not legal
analysis. Each finding links to its filing.
"""
from __future__ import annotations

import datetime as dt
import gzip
import html
import json
import logging
import re
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

log = logging.getLogger(__name__)

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"

# Forms that can mean new shares (or the right to sell them)
OFFERING_FORMS = {"424B1", "424B2", "424B3", "424B4", "424B5", "424B7", "S-1", "S-1/A", "S-3", "S-3/A", "F-1",
                  "F-1/A", "F-3", "F-3/A", "EFFECT", "S-3ASR", "F-3ASR", "S-1MEF", "POS AM", "D"}
TEXT_FORMS = {"424B1", "424B2", "424B3", "424B4", "424B5", "424B7", "8-K", "6-K", "S-1", "S-1/A", "S-3", "S-3/A",
              "F-1", "F-1/A", "F-3", "F-3/A", "10-Q", "10-K", "20-F"}


def _http(url: str, ua: str, timeout: float = 20.0, max_bytes: int | None = None) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=timeout) as r:          # noqa: S310 - fixed sec.gov hosts
        raw = r.read(max_bytes) if max_bytes else r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            try:
                raw = gzip.decompress(raw)
            except (OSError, EOFError):
                raw = gzip.GzipFile(fileobj=__import__("io").BytesIO(raw)).read()
    return raw


@dataclass
class Filing:
    accession: str
    form: str
    filed: str                     # YYYY-MM-DD
    accepted: str                  # acceptance date-time
    doc: str
    items: str = ""
    cik: int = 0

    @property
    def url(self) -> str:
        return ARCHIVE_URL.format(cik=self.cik, acc=self.accession.replace("-", ""), doc=self.doc)

    def to_json(self) -> dict:
        return {"form": self.form, "filed": self.filed, "accepted": self.accepted, "items": self.items,
                "url": self.url, "accession": self.accession}


def parse_submissions(d: dict) -> tuple[list[Filing], dict]:
    """Recent filings (newest first) and company info (name, sic, sic description, fiscal year end)."""
    cik = int(d.get("cik", 0) or 0)
    r = (d.get("filings") or {}).get("recent") or {}
    n = len(r.get("accessionNumber", []))
    out = []
    for i in range(n):
        out.append(Filing(r["accessionNumber"][i], r["form"][i], r["filingDate"][i],
                          (r.get("acceptanceDateTime") or [""] * n)[i], (r.get("primaryDocument") or [""] * n)[i],
                          (r.get("items") or [""] * n)[i], cik))
    info = {"name": d.get("name"), "sic": d.get("sic"), "sic_description": d.get("sicDescription"),
            "fiscal_year_end": d.get("fiscalYearEnd"), "tickers": d.get("tickers")}
    return out, info


def shares_outstanding(facts: dict) -> tuple[int | None, str | None]:
    """Latest dei:EntityCommonStockSharesOutstanding (summed across share classes on the same date)."""
    try:
        units = facts["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
    except (KeyError, TypeError):
        return None, None
    if not units:
        return None, None
    latest = max(u["end"] for u in units)
    same = [u for u in units if u["end"] == latest]
    last_filed = max(u.get("filed", "") for u in same)
    total = sum(int(u["val"]) for u in same if u.get("filed", "") == last_filed)   # share classes add up
    return total, latest


def cash_and_burn(facts: dict) -> tuple[float | None, float | None]:
    """(latest cash, average quarterly operating cash burn) from us-gaap facts; None when not reported."""
    g = (facts.get("facts") or {}).get("us-gaap") or {}
    cash = None
    for k in ("CashAndCashEquivalentsAtCarryingValue", "Cash", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"):
        u = ((g.get(k) or {}).get("units") or {}).get("USD")
        if u:
            cash = float(max(u, key=lambda x: x["end"])["val"])
            break
    burn = None
    u = ((g.get("NetCashProvidedByUsedInOperatingActivities") or {}).get("units") or {}).get("USD")
    if u:
        best = []
        for x in u:                                   # per-quarter figures where a period start is given
            if "start" in x:
                days = (dt.date.fromisoformat(x["end"]) - dt.date.fromisoformat(x["start"])).days
                if days > 0:
                    best.append((x["end"], float(x["val"]) * 91.0 / days))
        if best:
            best.sort()
            q = [v for _e, v in best[-4:]]
            avg = sum(q) / len(q)
            burn = -avg if avg < 0 else 0.0
    return cash, burn


def strip_html(raw: bytes | str) -> str:
    t = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else raw
    t = re.sub(r"(?is)<(script|style).*?</\1>", " ", t)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", html.unescape(t))


def _prices(text: str, pattern: str) -> list[float]:
    out = []
    for m in re.finditer("(?:" + pattern + ")" + r"[^$]{0,40}\$\s?(?P<v>\d{1,4}(?:,\d{3})*(?:\.\d+)?)", text, re.I):
        try:
            out.append(float(m.group("v").replace(",", "")))
        except ValueError:
            pass
    return out


def _amounts(text: str, pattern: str) -> list[float]:
    out = []
    for m in re.finditer("(?:" + pattern + ")" + r"[^$]{0,60}\$\s?(?P<v>\d{1,4}(?:,\d{3})*(?:\.\d+)?)\s*(?P<u>million|billion)?", text, re.I):
        try:
            v = float(m.group("v").replace(",", ""))
            v *= {"million": 1e6, "billion": 1e9}.get((m.group("u") or "").lower(), 1)
            out.append(v)
        except ValueError:
            pass
    return out


@dataclass
class Finding:
    kind: str
    points: int
    text: str
    url: str = ""
    filed: str = ""


@dataclass
class DilutionReport:
    symbol: str
    score: int = 0                                      # 0-100, higher = more dilution risk
    by_type: dict = field(default_factory=dict)         # kind -> points
    findings: list = field(default_factory=list)
    summary: str = ""
    confidence: str = "low"
    shares_out: int | None = None
    sic: str | None = None
    next_earnings_est: str | None = None

    def to_json(self) -> dict:
        return {"symbol": self.symbol, "score": self.score, "by_type": self.by_type, "summary": self.summary,
                "confidence": self.confidence, "shares_out": self.shares_out, "sic": self.sic,
                "next_earnings_est": self.next_earnings_est,
                "findings": [{"kind": f.kind, "points": f.points, "text": f.text, "url": f.url, "filed": f.filed}
                             for f in self.findings]}


KIND_ORDER = ["offering", "atm", "warrants", "equity line", "shelf", "cash", "deficiency", "reverse split", "cadence"]


def score_dilution(symbol: str, filings: list[Filing], texts: dict[str, str], price: float | None,
                   facts: dict | None = None, today: dt.date | None = None) -> DilutionReport:
    """SPEC §11 dilution risk scorer. `texts` maps accession -> plain text of the filings that were read.
    Priority (and weight): offerings at/near market, active ATM, in-the-money warrants/convertibles, equity lines
    and floors, shelf capacity, thin cash / going concern; plus deficiency notices, reverse splits, cadence."""
    today = today or dt.date.today()
    rep = DilutionReport(symbol)
    recent = [f for f in filings if (today - dt.date.fromisoformat(f.filed)).days <= 365]

    def add(kind: str, pts: int, text: str, f: Filing | None = None):
        rep.findings.append(Finding(kind, pts, text, f.url if f else "", f.filed if f else ""))

    for f in recent:
        age = (today - dt.date.fromisoformat(f.filed)).days
        t = texts.get(f.accession, "")
        fresh = age <= 30
        # 1. offerings priced at or near market
        if f.form in ("424B1", "424B4", "424B3", "424B7") or (f.form in ("8-K", "6-K") and re.search(
                r"registered direct|public offering|private placement|securities purchase agreement", t, re.I)):
            px = _prices(t, r"(offering|purchase) price (of|per share)|at a price of|price to the public")
            near = price is not None and px and min(abs(p - price) / price for p in px) <= 0.25
            pts = (30 if fresh else 12) + (10 if near else 0)
            what = "registered direct" if re.search(r"registered direct", t, re.I) else \
                "private placement (PIPE)" if re.search(r"private placement|pipe", t, re.I) else "offering"
            add("offering", pts, f"{what} {f.form} filed {f.filed}" + (f" at ${px[0]:.2f}" if px else ""), f)
        # 2. ATM program
        if re.search(r"at[- ]the[- ]market|equity distribution agreement|sales agreement|controlled equity offering", t, re.I) \
                and f.form in ("424B5", "424B3", "8-K", "6-K", "S-3", "F-3", "10-Q", "10-K"):
            cap = _amounts(t, r"aggregate (offering|gross sales) price of up to")
            min_px = _prices(t, r"minimum (sale|sales) price")
            pts = 18 if age <= 180 else 8
            note = f"ATM program ({f.form} {f.filed})" + (f", up to ${cap[0] / 1e6:.1f}M" if cap else "")
            if min_px and price is not None:
                if price >= min_px[0]:
                    pts += 8
                    note += f"; price is above its ${min_px[0]:.2f} minimum"
                else:
                    pts -= 6
                    note += f"; price is below its ${min_px[0]:.2f} minimum"
            add("atm", pts, note, f)
        # 3. warrants and convertibles in the money
        if t:
            wx = _prices(t, r"warrants?[^.]{0,80}exercise price (of|equal to)")
            cx = _prices(t, r"conversion price (of|equal to)")
            if price is not None:
                itm_w = [p for p in wx if p <= price]
                itm_c = [p for p in cx if p <= price]
                if itm_w:
                    add("warrants", 14 if age <= 180 else 7, f"warrants exercisable at ${min(itm_w):.2f} (in the money) in {f.form} {f.filed}", f)
                if itm_c:
                    add("warrants", 12 if age <= 180 else 6, f"convertible at ${min(itm_c):.2f} (in the money) in {f.form} {f.filed}", f)
        # 4. equity lines and floors
        if re.search(r"equity line|committed equity facility|equity purchase agreement|lincoln park|"
                     r"standby equity|white lion|keystone capital", t, re.I):
            floor = _prices(t, r"floor price (of|equal to)")
            pts = 12 if age <= 180 else 6
            note = f"equity line ({f.form} {f.filed})"
            if floor and price is not None:
                if price > floor[0]:
                    pts += 8
                    note += f"; price is above its ${floor[0]:.2f} floor"
                else:
                    note += f"; price is below its ${floor[0]:.2f} floor"
            add("equity line", pts, note, f)
        # 5. shelf registration
        if f.form in ("S-3", "F-3", "S-3ASR", "F-3ASR") or (f.form == "EFFECT"):
            cap = _amounts(t, r"(aggregate offering price of up to|up to)")
            baby = bool(re.search(r"I\.B\.6|one-third of (our|the) (public float|aggregate market value)", t))
            add("shelf", 8 if age <= 365 else 4, f"shelf {f.form} {f.filed}" + (f" up to ${cap[0] / 1e6:.0f}M" if cap else "")
                + (" (baby shelf: limited to 1/3 of public float a year)" if baby else ""), f)
        # going concern
        if f.form in ("10-Q", "10-K", "20-F") and re.search(r"substantial doubt", t, re.I):
            add("cash", 10, f"going-concern language in {f.form} {f.filed}", f)
        # deficiency notices and reverse splits
        if f.form in ("8-K", "6-K") and ("3.01" in (f.items or "") or re.search(r"deficiency|minimum bid price", t, re.I)):
            add("deficiency", 6, f"exchange deficiency notice {f.filed}", f)
        if re.search(r"reverse (stock )?split", t, re.I) and f.form in ("8-K", "6-K", "DEF 14A", "PRE 14A"):
            add("reverse split", 5, f"reverse split mentioned in {f.form} {f.filed}", f)

    # recent offering cadence
    offers = [f for f in recent if f.form in ("424B4", "424B5", "424B1", "424B3", "424B7")]
    if len(offers) >= 3:
        add("cadence", 8, f"{len(offers)} prospectus supplements in the last 12 months")
    # cash runway
    if facts:
        cash, burn = cash_and_burn(facts)
        if cash is not None and burn:
            quarters = cash / burn
            if quarters < 4:
                add("cash", 12 if quarters < 2 else 6, f"cash ${cash / 1e6:.1f}M covers about {quarters:.1f} quarters of burn")
        rep.shares_out = shares_outstanding(facts)[0]

    # dedupe: keep the strongest finding per kind and filing, cap each kind
    caps = {"offering": 40, "atm": 26, "warrants": 20, "equity line": 20, "shelf": 10, "cash": 20,
            "deficiency": 6, "reverse split": 5, "cadence": 8}
    for k in KIND_ORDER:
        pts = sum(f.points for f in rep.findings if f.kind == k)
        if pts:
            rep.by_type[k] = min(caps[k], pts)
    rep.score = min(100, sum(rep.by_type.values()))
    read = sum(1 for f in recent if f.accession in texts)
    rep.confidence = "high" if read >= 5 and facts else "medium" if read >= 2 else "low"
    top = sorted(rep.findings, key=lambda f: -f.points)[:3]
    rep.summary = "; ".join(f.text for f in top) if top else "no dilution filings found in the last 12 months"
    # earnings proximity: next 10-Q/10-K estimated from filing cadence (an estimate, SPEC §11)
    periodic = sorted((dt.date.fromisoformat(f.filed) for f in filings if f.form in ("10-Q", "10-K", "20-F")), reverse=True)
    if periodic:
        nxt = periodic[0] + dt.timedelta(days=91)
        while nxt < today:
            nxt += dt.timedelta(days=91)
        rep.next_earnings_est = nxt.isoformat()
    return rep


class EdgarClient:
    """Rate-limited EDGAR access. fetch(url) -> bytes can be injected for tests."""

    def __init__(self, user_agent: str, per_second: float = 8.0, fetch: Callable[[str], bytes] | None = None):
        self.ua = (user_agent or "").strip()
        self.fetch = fetch or (lambda url: _http(url, self.ua, max_bytes=3_000_000))
        self.min_gap = 1.0 / per_second
        self._last = 0.0
        self._lock = threading.Lock()
        self._ciks: dict[str, int] | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.ua) and "@" in self.ua             # the SEC wants a contact email in the User-Agent

    def _get(self, url: str) -> bytes:
        if not self.enabled:
            raise RuntimeError("sec.user_agent is not set")
        with self._lock:
            wait = self._last + self.min_gap - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
        return self.fetch(url)

    def cik(self, symbol: str) -> int | None:
        if self._ciks is None:
            d = json.loads(self._get(TICKERS_URL))
            self._ciks = {v["ticker"].upper(): int(v["cik_str"]) for v in d.values()}
        return self._ciks.get(symbol.upper())

    def submissions(self, cik: int) -> tuple[list[Filing], dict]:
        return parse_submissions(json.loads(self._get(SUBMISSIONS_URL.format(cik=cik))))

    def facts(self, cik: int) -> dict:
        try:
            return json.loads(self._get(FACTS_URL.format(cik=cik)))
        except Exception:  # noqa: BLE001 - small or foreign filers often have no XBRL facts
            return {}

    def text(self, f: Filing) -> str:
        return strip_html(self._get(f.url))[:400_000]


class FilingWatch:
    """New-filing alerts for watched tickers, plus the dilution report for each (refreshed on new filings).

    poll() is blocking (HTTP); the app runs it in a worker thread every `poll_s` seconds."""

    def __init__(self, client: EdgarClient, alert: Callable[[str, str, str], None], max_texts: int = 8):
        self.client = client
        self.alert = alert                           # (level, symbol, text)
        self.max_texts = max_texts
        self.seen: dict[str, set[str]] = {}
        self.reports: dict[str, DilutionReport] = {}
        self.info: dict[str, dict] = {}
        self.filings: dict[str, list[Filing]] = {}
        self.texts: dict[str, str] = {}
        self.facts: dict[str, dict] = {}

    def poll(self, symbols: list[str], prices: dict[str, float | None], today: dt.date | None = None) -> list[dict]:
        new_alerts = []
        for s in symbols:
            try:
                cik = self.client.cik(s)
                if cik is None:
                    continue
                filings, info = self.client.submissions(cik)
                self.info[s] = info
                first = s not in self.seen
                fresh = [f for f in filings if f.accession not in self.seen.get(s, set())]
                self.seen.setdefault(s, set()).update(f.accession for f in filings)
                self.filings[s] = filings
                if not first:
                    for f in fresh:
                        dil = f.form in OFFERING_FORMS or (f.form in ("8-K", "6-K") and any(
                            i in (f.items or "") for i in ("1.01", "3.02", "3.01", "5.03")))
                        msg = f"NEW FILING {f.form}{f' (items {f.items})' if f.items else ''} accepted {f.accepted or f.filed}" \
                              + (" · possible dilution" if dil else "")
                        self.alert("warn" if dil else "info", s, msg)
                        new_alerts.append({"symbol": s, **f.to_json(), "dilution": dil})
                if first or fresh:
                    self._rescore(s, cik, prices.get(s), today)
            except Exception:  # noqa: BLE001 - one ticker failing must not stop the others
                log.exception("EDGAR poll failed for %s", s)
        return new_alerts

    def _rescore(self, s: str, cik: int, price, today) -> None:
        today = today or dt.date.today()
        filings = self.filings.get(s, [])
        want = [f for f in filings if f.form in TEXT_FORMS
                and (today - dt.date.fromisoformat(f.filed)).days <= 365][: self.max_texts]
        for f in want:
            if f.accession not in self.texts:
                try:
                    self.texts[f.accession] = self.client.text(f)
                except Exception:  # noqa: BLE001
                    log.exception("could not read %s", f.url)
        if s not in self.facts:
            self.facts[s] = self.client.facts(cik)
        rep = score_dilution(s, filings, self.texts, None if price is None else float(price), self.facts[s], today)
        rep.sic = (self.info.get(s) or {}).get("sic")
        self.reports[s] = rep
