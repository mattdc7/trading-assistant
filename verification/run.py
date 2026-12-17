"""SPEC §16 verification tests, run against the IBKR PAPER account only.

Usage (IB Gateway paper running, API enabled on port 4002):
    python -m verification.run connect
    python -m verification.run ioc --symbol F          # 1: IOC entry in the current session
    python -m verification.run child_stop --symbol F   # 2: stop attached as a child order
    python -m verification.run trigger --symbol F      # 3: double bid/ask trigger accepted
    python -m verification.run exit_latency --symbol F # 4: modify-to-execute vs fresh order (decides 6.5 A/B/C)
    python -m verification.run modify_triggered --symbol F  # 5: modify a triggered stop-limit
    python -m verification.run modify_rate --symbol F  # 6: order-modification rate limit
    python -m verification.run tbt_slots                  # 7: tick-by-tick slot limit

Each test appends a dated result line to data/verification-results.md. Run 1-5 in each session (pre-market,
regular, after-hours, overnight) since the answers can differ by session. Use a liquid, cheap stock:
every test trades 1 share and flattens it.

Items 8-14 need observation over days or reading IBKR documents; docs/verification.md lists them as
checklists.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import statistics
import time
from pathlib import Path

from ib_async import IB, LimitOrder, Stock, StopLimitOrder

from engine.broker.ibkr import check_paper_accounts
from engine.config import load_config
from engine.sessions import SessionClock

# Results go to data/ (not tracked by git) so a local test run never blocks updates from GitHub.
DOC = Path(__file__).resolve().parent.parent / "data" / "verification-results.md"


def record(test: str, session: str, result: str, detail: str) -> None:
    line = f"| {dt.datetime.now():%Y-%m-%d %H:%M} | {test} | {session} | {result} | {detail} |\n"
    DOC.parent.mkdir(parents=True, exist_ok=True)
    with DOC.open("a") as f:
        f.write(line)
    print(line.strip())


async def connect(cfg) -> IB:
    k = cfg.broker.ibkr
    ib = IB()
    await ib.connectAsync(k.host, int(k.port), clientId=int(k.client_id) + 50, timeout=10)
    check_paper_accounts(ib.managedAccounts(), list(k.paper_account_prefixes))
    return ib


async def quote(ib: IB, c) -> tuple[float, float]:
    t = ib.reqMktData(c)
    for _ in range(50):
        await asyncio.sleep(0.1)
        if t.bid and t.ask and t.bid > 0 and t.ask > 0:
            return t.bid, t.ask
    raise RuntimeError("no quote")


async def wait_status(trade, statuses, timeout=10.0) -> str:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if trade.orderStatus.status in statuses:
            return trade.orderStatus.status
        await asyncio.sleep(0.02)
    return trade.orderStatus.status


async def flatten(ib: IB, c) -> None:
    for p in ib.positions():
        if p.contract.symbol == c.symbol and p.position:
            bid, ask = await quote(ib, c)
            act = "SELL" if p.position > 0 else "BUY"
            o = LimitOrder(act, abs(p.position), round(bid - 0.05, 2) if act == "SELL" else round(ask + 0.05, 2))
            o.outsideRth = True
            await wait_status(ib.placeOrder(c, o), {"Filled"}, 15)


# ------------------------------------------------------------------ tests
async def t_connect(ib, c, sess):
    record("0 connect", sess, "PASS", f"accounts {ib.managedAccounts()} (paper)")


async def t_ioc(ib, c, sess):
    bid, ask = await quote(ib, c)
    o = LimitOrder("BUY", 1, round(ask + 0.02, 2))
    o.tif, o.outsideRth = "IOC", True
    tr = ib.placeOrder(c, o)
    st = await wait_status(tr, {"Filled", "Cancelled", "Inactive", "ApiCancelled"})
    errs = [e.message for e in tr.log if e.errorCode]
    record("1 IOC entry", sess, "PASS" if st == "Filled" else "FAIL", f"status={st} errors={errs}")
    await flatten(ib, c)


async def t_child_stop(ib, c, sess):
    bid, ask = await quote(ib, c)
    parent = LimitOrder("BUY", 1, round(ask + 0.02, 2))
    parent.outsideRth, parent.transmit = True, False
    ptr = ib.placeOrder(c, parent)
    child = StopLimitOrder("SELL", 1, round(bid * 0.9 - 0.02, 2), round(bid * 0.9, 2))
    child.parentId, child.outsideRth, child.triggerMethod, child.tif = ptr.order.orderId, True, 1, "GTC"
    ctr = ib.placeOrder(c, child)
    await wait_status(ptr, {"Filled"})
    st = await wait_status(ctr, {"PreSubmitted", "Submitted"}, 5)
    record("2 child stop", sess, "PASS" if st in ("PreSubmitted", "Submitted") else "FAIL",
           f"parent={ptr.orderStatus.status} child={st}")
    ib.cancelOrder(ctr.order)
    await flatten(ib, c)


async def t_trigger(ib, c, sess):
    bid, ask = await quote(ib, c)
    o = StopLimitOrder("SELL", 1, round(bid * 0.8, 2), round(bid * 0.85, 2))
    o.triggerMethod, o.outsideRth, o.tif = 1, True, "GTC"
    # sell stop with no position would open a short; place a buy first so it is protective
    b = LimitOrder("BUY", 1, round(ask + 0.02, 2))
    b.outsideRth = True
    await wait_status(ib.placeOrder(c, b), {"Filled"})
    tr = ib.placeOrder(c, o)
    st = await wait_status(tr, {"PreSubmitted", "Submitted", "Inactive", "Cancelled"}, 5)
    errs = [e.message for e in tr.log if e.errorCode]
    record("3 double bid/ask trigger", sess, "PASS" if st in ("PreSubmitted", "Submitted") else "FAIL",
           f"status={st} errors={errs}")
    ib.cancelOrder(tr.order)
    await flatten(ib, c)


async def t_exit_latency(ib, c, sess, n=5):
    """Fill latency: (A) modify a resting stop so it triggers now, (B) modify it to a plain limit,
    (C) a fresh marketable limit. Decides SPEC 6.5 A/B/C (A must not be > 100 ms slower than C)."""
    res = {"A": [], "B": [], "C": []}
    for i in range(n):
        for method in ("A", "B", "C"):
            bid, ask = await quote(ib, c)
            b = LimitOrder("BUY", 1, round(ask + 0.02, 2))
            b.outsideRth = True
            await wait_status(ib.placeOrder(c, b), {"Filled"})
            if method == "C":
                t0 = time.perf_counter()
                o = LimitOrder("SELL", 1, round(bid, 2))
                o.outsideRth = True
                tr = ib.placeOrder(c, o)
            else:
                s = StopLimitOrder("SELL", 1, round(bid * 0.8, 2), round(bid * 0.85, 2))
                s.triggerMethod, s.outsideRth, s.tif = 1, True, "GTC"
                tr = ib.placeOrder(c, s)
                await wait_status(tr, {"PreSubmitted", "Submitted"})
                bid, ask = await quote(ib, c)
                t0 = time.perf_counter()
                if method == "A":
                    tr.order.auxPrice, tr.order.lmtPrice = round(ask, 2), round(bid, 2)
                else:
                    tr.order.orderType, tr.order.lmtPrice, tr.order.auxPrice = "LMT", round(bid, 2), 0.0
                ib.placeOrder(c, tr.order)
            st = await wait_status(tr, {"Filled", "Inactive", "Cancelled"}, 15)
            dt_ms = (time.perf_counter() - t0) * 1000
            res[method].append(dt_ms if st == "Filled" else float("inf"))
            if st != "Filled":
                ib.cancelOrder(tr.order)
            await flatten(ib, c)
    med = {k: statistics.median(v) for k, v in res.items()}
    verdict = "A" if med["A"] - med["C"] <= 100 else ("B" if med["B"] - med["C"] <= 100 else "C")
    record("4 exit latency", sess, f"use {verdict}",
           " ".join(f"{k}={v:.0f}ms" for k, v in med.items()) + " (median of %d)" % n)


async def t_modify_triggered(ib, c, sess):
    bid, ask = await quote(ib, c)
    b = LimitOrder("BUY", 1, round(ask + 0.02, 2))
    b.outsideRth = True
    await wait_status(ib.placeOrder(c, b), {"Filled"})
    # trigger immediately but with a limit far below so it rests unfilled... a SELL limit below bid fills;
    # so use a limit ABOVE the market: triggered, not fillable.
    s = StopLimitOrder("SELL", 1, round(ask + 1.0, 2), round(ask + 0.5, 2))
    s.triggerMethod, s.outsideRth = 1, True
    tr = ib.placeOrder(c, s)
    await asyncio.sleep(3)
    before = tr.orderStatus.status
    tr.order.lmtPrice = round(bid, 2)
    ib.placeOrder(c, tr.order)
    st = await wait_status(tr, {"Filled", "Inactive", "Cancelled"}, 10)
    errs = [e.message for e in tr.log if e.errorCode]
    record("5 modify triggered stop", sess, "PASS" if st == "Filled" else "FAIL (use cancel/replace)",
           f"before={before} after={st} errors={errs}")
    if st != "Filled":
        ib.cancelOrder(tr.order)
    await flatten(ib, c)


async def t_modify_rate(ib, c, sess, n=40):
    bid, ask = await quote(ib, c)
    o = LimitOrder("BUY", 1, round(bid * 0.5, 2))
    o.outsideRth = True
    tr = ib.placeOrder(c, o)
    await wait_status(tr, {"PreSubmitted", "Submitted"})
    errs0 = len(tr.log)
    t0 = time.perf_counter()
    for i in range(n):
        tr.order.lmtPrice = round(bid * 0.5 - 0.01 * (i % 5), 2)
        ib.placeOrder(c, tr.order)
        await asyncio.sleep(0.02)
    await asyncio.sleep(2)
    errs = [e.message for e in tr.log[errs0:] if e.errorCode]
    record("6 modify rate", sess, "INFO", f"{n} modifies in {time.perf_counter()-t0:.2f}s, errors={errs[:3]}")
    ib.cancelOrder(tr.order)


async def t_tbt_slots(ib, c, sess):
    syms = ["AAPL", "MSFT", "AMZN", "NVDA", "TSLA", "META", "GOOGL", "AMD", "INTC", "F", "T", "BAC"]
    errors = []
    ib.errorEvent += lambda rid, code, msg, con=None: errors.append((code, msg))
    for s in syms:
        ib.reqTickByTickData(Stock(s, "SMART", "USD"), "AllLast")
        await asyncio.sleep(0.5)
    limit_errs = [e for e in errors if e[0] in (10190, 10189, 10186)]
    ok = len(syms) - len(limit_errs)
    record("7 tick-by-tick slots", sess, "INFO", f"{ok} of {len(syms)} subscriptions accepted; errors={limit_errs[:2]}")


TESTS = {"connect": t_connect, "ioc": t_ioc, "child_stop": t_child_stop, "trigger": t_trigger,
         "exit_latency": t_exit_latency, "modify_triggered": t_modify_triggered, "modify_rate": t_modify_rate,
         "tbt_slots": t_tbt_slots}


async def main_async(args) -> None:
    cfg = load_config(args.config)
    ib = await connect(cfg)
    try:
        c = Stock(args.symbol, "SMART", "USD")
        await ib.qualifyContractsAsync(c)
        sess = SessionClock(cfg).session(time.time()).value
        await TESTS[args.test](ib, c, sess)
    finally:
        ib.disconnect()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("test", choices=sorted(TESTS))
    ap.add_argument("--symbol", default="F")
    ap.add_argument("--config")
    asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    main()
