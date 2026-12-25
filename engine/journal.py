"""Trading journal (trader request 2026-12-20), filled automatically from fills, trades and recorded ticker data.

Three views, all read from data/engine.sqlite:
- session_trades(): one ticker's trades in a session, entries numbered 1, 2, ... and exits 1a, 1b, ...
- day_rows(): one row per ticker per day (the trader's per-trade sheet: shares and averages, day-trade and
  realized/unrealized P&L, overnight position, fees by type, hard-to-borrow, est. overnight borrow cost)
- month(): the monthly calendar (daily and weekly P&L and # symbols, totals, averages, extremes, cost lines)
- ticker_log(): every scanned or traded ticker per day (volumes by session, float proxy, shares outstanding,
  high/low, fees, P&L, strategy, chart thumbnail)

Fee lines are estimates where IBKR reports one total: SEC (Section 31, sells) and FINRA TAF (sells) are computed
from the fills; commission is the reported total minus those; ECN fees can't be split out of IBKR's total and show
0 on the Fixed plan. Locate fees are 0 at IBKR (it has no per-trade locates). Data/software and paid interest are
entered by hand per month.
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
from decimal import Decimal

from .models import D

SCHEMA = """
CREATE TABLE IF NOT EXISTS ticker_log (day TEXT, symbol TEXT, body TEXT, PRIMARY KEY (day, symbol));
CREATE TABLE IF NOT EXISTS journal_notes (scope TEXT, key TEXT, field TEXT, value TEXT, PRIMARY KEY (scope, key, field));
"""

ZERO = Decimal(0)


def ensure(store) -> None:
    store.db.executescript(SCHEMA)


def reg_fees(action: str, qty: int, price: Decimal, cfg) -> tuple[Decimal, Decimal]:
    """(SEC Section 31, FINRA TAF) on a sale; zero on buys. Rates from config `fees`."""
    if action != "SELL":
        return ZERO, ZERO
    f = cfg.get("fees", {}) if cfg is not None else {}
    sec = D(qty) * D(price) * D(f.get("sec_per_million", "20.60")) / D(1_000_000)
    taf = min(D(qty) * D(f.get("finra_taf_per_share", "0.000195")), D(f.get("finra_taf_max", "9.79")))
    return sec.quantize(Decimal("0.0001")), taf.quantize(Decimal("0.0001"))


def _day(clock, ts: float) -> str:
    return clock.to_et(ts).date().isoformat()


# ---------------------------------------------------------------------- notes (hand-entered fields)
def set_note(store, scope: str, key: str, field: str, value) -> None:
    ensure(store)
    store.db.execute("INSERT OR REPLACE INTO journal_notes VALUES (?,?,?,?)", (scope, key, field, str(value)))


def notes(store, scope: str) -> dict[str, dict]:
    ensure(store)
    out: dict[str, dict] = {}
    for key, field, value in store.db.execute("SELECT key, field, value FROM journal_notes WHERE scope=?", (scope,)):
        out.setdefault(key, {})[field] = value
    return out


# ---------------------------------------------------------------------- session trades (the button)
def session_trades(store, clock, symbol: str, day: str) -> list[dict]:
    rows = [r for r in store.executions() if r["symbol"] == symbol and _day(clock, r["ts"]) == day]
    order: list[str] = []
    by: dict[str, list] = {}
    for r in rows:
        if r["trade_id"] not in by:
            order.append(r["trade_id"])
        by.setdefault(r["trade_id"], []).append(r)
    closed = {j["trade_id"]: j for j in store.journal_rows() if j.get("trade_id")}
    out = []
    for n, tid in enumerate(order, 1):
        fills = by[tid]
        entries, exits = [], []
        for r in fills:
            item = {"ts": r["ts"], "qty": r["qty"], "price": r["fill"], "action": r["action"],
                    "slip": r.get("slip_dollars"), "origin": r.get("origin", "")}
            (entries if r["role"] == "entry" else exits).append(item)
        for i, e in enumerate(entries):
            e["label"] = f"{n}" if i == 0 else f"{n}+{i}"            # adds to the same trade: 1+1, 1+2
        for i, x in enumerate(exits):
            x["label"] = f"{n}{_letters(i)}"                          # exits: 1a, 1b, ... 1z, 1aa
        j = closed.get(tid)
        out.append({"n": n, "trade_id": tid, "side": "long" if entries and entries[0]["action"] == "BUY" else "short",
                    "entries": entries, "exits": exits, "open": j is None,
                    "net": None if j is None else j.get("net"), "realized": None if j is None else j.get("realized"),
                    "setup": None if j is None else j.get("setup")})
    return out


def _letters(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(97 + r) + s
    return s


# ---------------------------------------------------------------------- per ticker per day (photo 2)
def day_rows(store, clock, day: str, account: str = "", live=None, cfg=None) -> list[dict]:
    """live(symbol) -> {"price", "prev_close", "close", "open_trade": {held, avg, side} | None} for today."""
    ex = [r for r in store.executions() if _day(clock, r["ts"]) == day]
    trades = with_short_costs(store, clock, [j for j in store.journal_rows() if j.get("trade_id")])
    tnotes = notes(store, "ticker")
    closed_today = {}
    for j in trades:
        if _day(clock, j["ts"]) == day:
            closed_today.setdefault(j["symbol"], []).append(j)
    tlog = ticker_log_rows(store, day)
    syms = sorted({r["symbol"] for r in ex} | set(closed_today))
    out = []
    for s in syms:
        f = [r for r in ex if r["symbol"] == s]
        buys = [r for r in f if r["action"] == "BUY"]
        sells = [r for r in f if r["action"] == "SELL"]
        bq, sq = sum(int(r["qty"]) for r in buys), sum(int(r["qty"]) for r in sells)
        bavg = sum(D(r["fill"]) * int(r["qty"]) for r in buys) / bq if bq else None
        savg = sum(D(r["fill"]) * int(r["qty"]) for r in sells) / sq if sq else None
        sec = sum(D(r.get("sec_est") or 0) for r in f)
        taf = sum(D(r.get("finra_est") or 0) for r in f)
        comm_total = sum(D(r.get("commission") or 0) for r in f)
        comm = max(ZERO, comm_total - sec - taf)
        cl = closed_today.get(s, [])
        realized = sum(D(j["realized"]) for j in cl)
        locate = sum(j["locate"] for j in cl)
        borrow = sum(j["borrow"] for j in cl)
        basis = "; ".join(sorted({j["borrow_basis"] for j in cl if j["borrow_basis"]}))
        short_cost = D(str(round(locate + borrow, 4)))
        lv = live(s) if live else {}
        ot = (lv or {}).get("open_trade")
        lg = tlog.get(s, {})
        price = (lv or {}).get("price") or lg.get("close")
        unreal = None
        if ot and price is not None:
            unreal = (D(price) - D(ot["avg"])) * ot["held"] * (1 if ot["side"] == "long" else -1)
        side = "long" if (buys and (not sells or buys[0]["ts"] <= sells[0]["ts"])) else "short"
        swing = bool(ot) or any(_day(clock, j.get("opened_ts") or j["ts"]) != day for j in cl)
        fee_rate = lg.get("fee_rate")
        over_cost = None
        if ot and ot["side"] == "short" and fee_rate is not None and price is not None:
            from .borrow import overnight_cost
            over_cost = overnight_cost(ot["held"], float(price), float(fee_rate))
        trades_n = len({r["trade_id"] for r in f})
        g = lambda x: None if x is None else float(round(D(x), 4))
        out.append({
            "date": day, "account": account, "side": side, "symbol": s, "trades": trades_n,
            "setup": setup_for(store, day, s, lg, side), "shots": shots(day).get(s, {}),
            "bought": bq, "b_avg": g(bavg), "sold": sq, "s_avg": g(savg), "net_shares": bq - sq,
            "current": g(price), "day_pnl": g(realized - comm_total - short_cost), "overnight_pos": (ot or {}).get("held", 0),
            "overnight_avg": g((ot or {}).get("avg")), "prev_close": g((lv or {}).get("prev_close") or lg.get("prev_close")),
            "ecn": 0.0, "sec": g(sec), "finra": g(taf), "comm": g(comm),
            "htb": lg.get("htb"), "htb_shares": lg.get("shortable_shares"), "swing": swing,
            "realized": g(realized), "unrealized": g(unreal),
            "cost_per_share": g(comm_total / (bq + sq)) if bq + sq else None,
            "locate_pct": g(fee_rate), "close": g(lg.get("close")), "est_overnight_cost": g(over_cost),
            "locate": tnotes.get(f"{day}:{s}", {}).get("locate", ""), "locate_cost": g(locate),
            "borrow": g(borrow), "borrow_basis": basis, "borrow_actual": tnotes.get(f"{day}:{s}", {}).get("borrow_actual", ""),
            "gross": g(realized), "net": g(realized - comm_total - short_cost), "fees_total": g(comm_total + short_cost)})
    return out


# ---------------------------------------------------------------------- month calendar (photo 1)
def with_short_costs(store, clock, rows: list[dict]) -> list[dict]:
    """Each closed trade with its short locate and borrow costs taken off (trader request 2026-12-25).

    * locate: per ticker per day, typed on the day sheet (IBKR sells no locates, so normally $0), shared evenly
      by that day's shorts in the ticker.
    * borrow: estimated for each night a short is held (IBKR: 102% of the price rounded up to a dollar x the
      fee rate / 360, SPEC section 13) from the fee rate logged that day; IBKR's actual charge, typed on the
      day sheet, replaces the estimate. A short opened and closed the same day is taken as $0 but marked
      unverified: whether IBKR charges anything for it is not confirmed.
    Adds locate, borrow, borrow_basis, net_before_short_costs; net and net_r then include them."""
    import datetime as _dt

    from .borrow import overnight_cost
    tn = notes(store, "ticker")
    logs: dict[str, dict] = {}
    out, groups = [], {}
    for j in rows:
        j = dict(j)
        j["net_before_short_costs"] = j["net"]
        j["locate"], j["borrow"], j["borrow_basis"] = 0.0, 0.0, ""
        if j.get("side") == "short":
            o_day, c_day = _day(clock, j.get("opened_ts") or j["ts"]), _day(clock, j["ts"])
            nights = (_dt.date.fromisoformat(c_day) - _dt.date.fromisoformat(o_day)).days
            if o_day not in logs:
                logs[o_day] = ticker_log_rows(store, o_day)
            rate = logs[o_day].get(j["symbol"], {}).get("fee_rate")
            if nights <= 0:
                j["borrow_basis"] = "same day: $0 assumed (whether IBKR charges is unverified)"
            elif rate is None:
                j["borrow_basis"] = f"{nights} night(s): no fee rate logged, enter IBKR's charge"
            else:
                j["borrow"] = (overnight_cost(int(j["shares"]), float(j["avg"]), float(rate)) or 0.0) * nights
                j["borrow_basis"] = f"estimate: {nights} night(s) at {float(rate):.1f}%/yr"
            groups.setdefault(f"{c_day}:{j['symbol']}", []).append(j)
        out.append(j)
    for key, js in groups.items():
        nt = tn.get(key, {})
        loc = _num_note(nt.get("locate"))
        if loc:
            for j in js:
                j["locate"] = loc / len(js)
        act = _num_note(nt.get("borrow_actual"))
        if nt.get("borrow_actual") not in (None, ""):
            est = sum(j["borrow"] for j in js)
            for j in js:
                j["borrow"] = act * (j["borrow"] / est if est else 1 / len(js))
                j["borrow_basis"] = "IBKR actual"
    for j in out:
        net = float(j["net"]) - j["locate"] - j["borrow"]
        j["net"] = str(round(net, 4))
        risk = float(j.get("r") or 0) * int(j.get("shares") or 0)
        if risk:
            j["net_r"] = str(round(net / risk, 4))
    return out


def _num_note(v) -> float:
    try:
        return float(v) if v not in (None, "") else 0.0
    except ValueError:
        return 0.0


def performance(rows: list[dict]) -> dict:
    """Win rate after costs, average net R on winners and losers, and the break-even win rate those imply
    (trader request 2026-12-25). A win is a trade whose net (after commissions and fees) is above zero;
    a trade that nets exactly zero counts as neither. R is the trade's planned risk in dollars.
    Break-even win rate = avg loss R / (avg win R + avg loss R)."""
    nets = [float(j["net"]) for j in rows]
    wins = sum(1 for n in nets if n > 0)
    losses = sum(1 for n in nets if n < 0)
    rs = [(float(j["net"]), float(j["net_r"])) for j in rows if j.get("net_r") not in (None, "")]
    win_r = [r for n, r in rs if n > 0]
    loss_r = [-r for n, r in rs if n < 0]
    avg = lambda xs: sum(xs) / len(xs) if xs else None  # noqa: E731
    aw, al = avg(win_r), avg(loss_r)
    decided = wins + losses
    gross = [float(j.get("realized") or 0) for j in rows]
    g_w, g_l = sum(1 for g in gross if g > 0), sum(1 for g in gross if g < 0)
    return {"trades": len(rows), "wins": wins, "losses": losses,
            "win_rate": round(wins / decided, 4) if decided else None,
            "wins_before_costs": g_w, "losses_before_costs": g_l,
            "win_rate_before_costs": round(g_w / (g_w + g_l), 4) if g_w + g_l else None,
            "avg_win_r": None if aw is None else round(aw, 2), "avg_loss_r": None if al is None else round(al, 2),
            "breakeven_win_rate": round(al / (aw + al), 4) if aw and al else None,
            "expectancy_r": None if not rs else round(avg([r for _, r in rs]), 3),
            "trades_with_r": len(rs),
            "same_day_shorts": sum(1 for j in rows if str(j.get("borrow_basis", "")).startswith("same day"))}


def month(store, clock, year: int, mon: int) -> dict:
    trades = with_short_costs(store, clock, [j for j in store.journal_rows() if j.get("trade_id")])
    ex = store.executions()
    days: dict[str, dict] = {}
    per_trade = []
    in_month = [j for j in trades if _day(clock, j["ts"]).startswith(f"{year:04d}-{mon:02d}")]
    for j in in_month:
        d = _day(clock, j["ts"])
        a = days.setdefault(d, {"net": 0.0, "gross": 0.0, "symbols": set(), "shares": 0})
        net, gross = float(j["net"]), float(j["realized"])
        a["net"] += net
        a["gross"] += gross
        a["symbols"].add(j["symbol"])
        a["shares"] += int(j["shares"])
        value = float(D(j["avg"]) * int(j["shares"])) if j.get("avg") else 0.0
        per_trade.append({"net": net, "gross": gross, "pct": gross / value * 100 if value else None})
    m_ex = [r for r in ex if _day(clock, r["ts"]).startswith(f"{year:04d}-{mon:02d}")]
    sec = sum(float(r.get("sec_est") or 0) for r in m_ex)
    taf = sum(float(r.get("finra_est") or 0) for r in m_ex)
    comm_total = sum(float(r.get("commission") or 0) for r in m_ex)
    nt = notes(store, "month").get(f"{year:04d}-{mon:02d}", {})
    data_sw = float(nt.get("data_software") or 0)
    interest = float(nt.get("paid_interest") or 0)
    borrows = sum(j["borrow"] for j in in_month)          # per short trade (estimate or IBKR actual)
    locates = sum(j["locate"] for j in in_month)
    # calendar weeks Mon-Fri
    weeks = []
    for wk in calendar.Calendar(0).monthdatescalendar(year, mon):
        row = []
        for d in wk[:5]:
            iso = d.isoformat()
            a = days.get(iso)
            row.append({"date": iso, "in_month": d.month == mon, "net": None if a is None else round(a["net"], 2),
                        "symbols": 0 if a is None else len(a["symbols"]),
                        "tickers": [] if a is None else sorted(a["symbols"])})
        if any(c["in_month"] for c in row):
            weeks.append({"days": row, "net": round(sum(c["net"] or 0 for c in row if c["in_month"]), 2),
                          "symbols": sum(c["symbols"] for c in row if c["in_month"])})
    wins = [t for t in per_trade if t["gross"] > 0]          # $ and % stats below stay gross (as on the sheet)
    losses = [t for t in per_trade if t["gross"] < 0]
    perf_m, perf_all = performance(in_month), performance(trades)
    avg = lambda xs: round(sum(xs) / len(xs), 2) if xs else None
    gross = sum(t["gross"] for t in per_trade)
    net_trades = sum(t["net"] for t in per_trade)
    traded_days = [a for a in days.values()]
    return {"year": year, "month": mon, "weeks": weeks,
            "totals": {"symbols": len({s for a in traded_days for s in a["symbols"]}),
                       "shares": sum(a["shares"] for a in traded_days),
                       "average_day": avg([a["net"] for a in traded_days]),
                       "avg_win": avg([t["gross"] for t in wins]), "avg_loss": avg([t["gross"] for t in losses]),
                       "avg_pct_gain": avg([t["pct"] for t in wins if t["pct"] is not None]),
                       "avg_pct_loss": avg([t["pct"] for t in losses if t["pct"] is not None]),
                       "avg_net_gain": avg([t["net"] for t in per_trade if t["net"] > 0]),
                       "avg_net_loss": avg([t["net"] for t in per_trade if t["net"] < 0]),
                       "largest_profit": max((t["gross"] for t in per_trade), default=None),
                       "largest_loss": min((t["gross"] for t in per_trade), default=None),
                       "largest_pct_gain": max((t["pct"] for t in per_trade if t["pct"] is not None), default=None),
                       "largest_pct_loss": min((t["pct"] for t in per_trade if t["pct"] is not None), default=None),
                       "largest_net_gain": max((t["net"] for t in per_trade), default=None),
                       "largest_net_loss": min((t["net"] for t in per_trade), default=None),
                       # W/L counts after costs: a trade up 21 cents gross that lost on commission is a loss
                       "trades": len(per_trade), "wins": perf_m["wins"], "losses": perf_m["losses"]},
            "perf": {"month": perf_m, "all": perf_all},
            "costs": {"gross": round(gross, 2), "locate_fees": round(locates, 2), "comm": round(max(0.0, comm_total - sec - taf), 2),
                      "borrows": round(borrows, 2), "sec": round(sec, 2), "finra": round(taf, 2),
                      "data_software": round(data_sw, 2), "rebate_ecn": 0.0, "paid_interest": round(interest, 2),
                      # trades' net already has commissions, fees, locates and borrows off
                      "net": round(net_trades - data_sw - interest, 2)}}


# ---------------------------------------------------------------------- ticker log (photos 3 and 4)
def save_ticker_log(store, day: str, symbol: str, body: dict) -> None:
    ensure(store)
    old = store.db.execute("SELECT body FROM ticker_log WHERE day=? AND symbol=?", (day, symbol)).fetchone()
    merged = {**(json.loads(old[0]) if old else {}), **{k: v for k, v in body.items() if v is not None}}
    if old and json.loads(old[0]).get("first_seen"):
        merged["first_seen"] = json.loads(old[0])["first_seen"]          # entry time = first time it was logged
    store.db.execute("INSERT OR REPLACE INTO ticker_log VALUES (?,?,?)", (day, symbol, json.dumps(merged, default=str)))


def ticker_log_rows(store, day: str) -> dict[str, dict]:
    ensure(store)
    return {s: json.loads(b) for s, b in store.db.execute("SELECT symbol, body FROM ticker_log WHERE day=?", (day,))}


def ticker_log(store, clock, day: str, broker_name: str = "IBKR") -> list[dict]:
    """One row per scanned or traded ticker for the day, in the order the day happens:
    who/when -> setup -> price story (prev close, PM high, open, HOD, fade, close, AH) -> volume and float ->
    borrow -> trade costs and P&L."""
    logs = ticker_log_rows(store, day)
    dr = {r["symbol"]: r for r in day_rows(store, clock, day)}
    tr = {}
    for j in store.journal_rows():
        if j.get("trade_id") and _day(clock, j["ts"]) == day:
            tr.setdefault(j["symbol"], []).append(j)
    nt = notes(store, "ticker")
    out = []
    for s in sorted(set(logs) | set(dr)):
        lg, d = logs.get(s, {}), dr.get(s, {})
        first = lg.get("first_seen")
        t_seen = clock.to_et(first).strftime("%H:%M:%S") if first else None
        ts_first_trade = min((j.get("opened_ts") or j["ts"] for j in tr.get(s, [])), default=None)
        shares = (d.get("bought") or 0) + (d.get("sold") or 0)
        comm = d.get("comm")
        n = nt.get(f"{day}:{s}", {})
        setups = sorted({j.get("setup") for j in tr.get(s, []) if j.get("setup") not in (None, "", "long", "short")})
        hod_t = lg.get("hod_time")
        avg_vol = lg.get("avg_vol")
        day_vol = (lg.get("vol_pm") or 0) + (lg.get("vol_reg") or 0)
        side = d.get("side")
        out.append({
            # who and when
            "date": day, "symbol": s, "traded": bool(d), "time_seen": t_seen,
            "time_entry": clock.to_et(ts_first_trade).strftime("%H:%M:%S") if ts_first_trade else None,
            "ls": (side or "")[:1].upper(), "broker": broker_name,
            # setup
            "setup": setup_for(store, day, s, lg, side), "setup_auto": ", ".join(lg.get("setup_tags") or []),
            "setup_final": lg.get("setup_final"), "green_streak": lg.get("green_streak"),
            "strategy": n.get("strategy") or ", ".join(setups),
            # price story, in time order
            "prev_close": lg.get("prev_close"),
            "pm_high": lg.get("pm_high"), "pct_pm_high": lg.get("pct_pm_high"),
            "open": lg.get("open"), "pct_open": lg.get("pct_open"),
            "hod": lg.get("hod"), "hod_time": clock.to_et(hod_t).strftime("%H:%M") if hod_t else None,
            "pct_hod": lg.get("pct_hod"), "pct_open_to_hod": lg.get("pct_open_to_hod"),
            "low_after_hod": lg.get("low_after_hod"), "pct_low_from_hod": lg.get("pct_low_from_hod"),
            "lod": lg.get("lod"), "close": lg.get("reg_close", lg.get("close")), "pct_close": lg.get("pct_close"),
            "pct_close_from_high": lg.get("pct_close_from_high"),
            "ah_high": lg.get("ah_high"), "pct_ah_high": lg.get("pct_ah_high"),
            "high": lg.get("high"), "low": lg.get("low"), "pct_up_max": lg.get("max_pct"),
            # volume and float
            "vol_pm": lg.get("vol_pm"), "vol_reg": lg.get("vol_reg"), "vol_ah": lg.get("vol_ah"), "avg_vol": avg_vol,
            "rel_vol": round(day_vol / avg_vol, 2) if avg_vol else None,
            "float": lg.get("float_proxy"), "shares_out": lg.get("shares_out"),
            # borrow
            "htb": lg.get("htb"), "shortable_shares": lg.get("shortable_shares"), "fee_rate": lg.get("fee_rate"),
            # trade costs and result
            "shares_traded": shares or None,
            "comm_per_share": round(comm / shares, 5) if comm is not None and shares else None, "comm": comm,
            "qty_loc": 0, "locate_per_share": None, "locates": 0.0,
            "ecn_b": 0.0, "ecn_s": 0.0, "ecn_t": 0.0, "fees": d.get("fees_total"),
            "gross": d.get("gross"), "net": d.get("net"),
            "photo": [j.get("thumb") for j in tr.get(s, []) if j.get("thumb")]})
    return out


def setup_for(store, day: str, symbol: str, lg: dict, side: str | None) -> str:
    """The trader's own setup if typed in, else the automatic day-type tags that fit the trade's direction."""
    from .daytype import for_side
    n = notes(store, "ticker").get(f"{day}:{symbol}", {})
    if n.get("setup"):
        return n["setup"]
    return ", ".join(for_side(lg.get("setup_tags") or [], side))


def shots(day: str, root: str = "data") -> dict[str, dict[str, str]]:
    """Saved chart pictures for the day: {symbol: {"0": whole day, "1": trade 1, ...}}."""
    from pathlib import Path
    out: dict[str, dict[str, str]] = {}
    folder = Path(root) / "shots" / day
    if not folder.is_dir():
        return out
    for f in sorted(folder.glob("*.png")):
        sym, _, n = f.stem.rpartition("_")
        if sym:
            out.setdefault(sym, {})[n] = f.as_posix()
    return out


def growth(store, clock, start: float) -> dict:
    """Account growth: the virtual balance after every closed trade, and at each day's end."""
    bal = float(start)
    trades, days = [], {}
    for j in store.journal_rows():
        if not j.get("trade_id") or j.get("net") is None:
            continue
        bal += float(j["net"])
        d = _day(clock, j["ts"])
        trades.append({"ts": j["ts"], "day": d, "symbol": j["symbol"], "net": round(float(j["net"]), 2),
                       "balance": round(bal, 2)})
        a = days.setdefault(d, {"day": d, "net": 0.0, "trades": 0})
        a["net"] = round(a["net"] + float(j["net"]), 2)
        a["trades"] += 1
        a["balance"] = round(bal, 2)
    peak, dd = float(start), 0.0
    for t in trades:
        peak = max(peak, t["balance"])
        dd = min(dd, t["balance"] - peak)
    return {"start": float(start), "balance": round(bal, 2), "trades": trades, "days": list(days.values()),
            "max_drawdown": round(dd, 2), "return_pct": round((bal / float(start) - 1) * 100, 2) if start else None}


def live_ticker_snapshot(engine, sym: str, intel=None, tracker=None) -> dict:
    """What to store in ticker_log for one ticker now."""
    m = engine._m(sym)
    vols = {"pm": 0, "reg": 0, "ah": 0}
    for seg in m.vwap_segments:
        if m.day is not None and seg.anchor.date() == m.day:
            k = {4: "pm", 9: "reg", 16: "ah"}.get(seg.anchor.hour)
            if k:
                vols[k] += seg.vol
    daily = m.daily[-30:]
    avg_vol = int(sum(int(b.get("volume") or 0) for b in daily) / len(daily)) if daily else None
    highs = [x for x in (m.pm_high, m.hod, m.ah_high) if x is not None]
    lows = [x for x in (m.pm_low, m.lod, m.ah_low) if x is not None]
    rep = intel.filings.reports.get(sym) if intel is not None and intel.filings is not None else None
    b = intel.borrow.last.get(sym) if intel is not None and intel.borrow is not None else None
    w = tracker.watched.get(sym) if tracker is not None else None
    lvl = (b or {}).get("shortable_level")
    from .daytype import classify, day_stats
    bars = [x for x in m.bars_1m.bars if m.day is None or engine.clock.to_et(x.t).date() == m.day]
    if m.bars_1m.current is not None:
        bars.append(m.bars_1m.current)
    st = day_stats(bars, engine.clock, m.prev_close)
    now_et = engine.clock.to_et(engine.now())
    final = now_et.hour >= 16
    px = st["close"] if final and st["close"] is not None else (None if m.last is None else float(m.last))
    dtp = classify(m.daily, m.prev_close, st["open"], px, engine.cfg, final=final)
    story = {k: st[k] for k in ("pm_high", "open", "hod", "hod_time", "low_after_hod", "lod", "ah_high", "ah_low",
                                "pct_pm_high", "pct_open", "pct_hod", "pct_open_to_hod", "pct_low_from_hod",
                                "pct_close", "pct_close_from_high", "pct_ah_high")}
    story["reg_close"] = st["close"]
    story.update(setup_tags=dtp["tags"], setup_final=dtp["final"], green_streak=dtp["green_streak"])
    if any(st[k] for k in ("vol_pm", "vol_reg", "vol_ah")):
        vols = {"pm": st["vol_pm"], "reg": st["vol_reg"], "ah": st["vol_ah"]}
    return {**story,"first_seen": (w.first_seen if w else engine.now()), "prev_close": None if m.prev_close is None else float(m.prev_close),
            "high": float(max(highs)) if highs else None, "low": float(min(lows)) if lows else None,
            "close": None if m.last is None else float(m.last), "vol_pm": vols["pm"], "vol_reg": vols["reg"],
            "vol_ah": vols["ah"], "avg_vol": avg_vol,
            "shares_out": rep.shares_out if rep else None, "float_proxy": rep.shares_out if rep else None,
            "max_pct": None if w is None else float(w.max_pct),
            "shortable_shares": (b or {}).get("shortable_shares"), "fee_rate": (b or {}).get("fee_rate"),
            "htb": None if lvl is None and (b or {}).get("fee_rate") is None else
            bool((lvl is not None and lvl <= 2.5) or ((b or {}).get("fee_rate") or 0) >= 10)}
