"""Risk Engine as its own small process (SPEC §3, §14), plus the clients the engine uses.

Protocol: one JSON object per line over localhost TCP. {"op": ..., "args": {...}} -> {"ok": true, "result": ...}

Fail closed: if the service doesn't answer, the client refuses new entries. Loss reports that
can't be delivered are kept in a local outbox file and retried; entries stay blocked until it drains,
so a loss is never silently dropped. Stops and exits never depend on this service.

Run:  python -m engine.risk.service [--config path]
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import socket
from decimal import Decimal
from pathlib import Path

from ..config import load_config
from ..models import D, Rejection
from .core import Limits, RiskEngine


# ------------------------------------------------------------------ server side
def _dispatch(engine: RiskEngine, op: str, a: dict):
    day = lambda: dt.date.fromisoformat(a["today"])
    if op == "start_day":
        lim = engine.start_day(day(), D(a["net_liq"]))
        return {k: str(v) for k, v in lim.__dict__.items()}
    if op == "check_entry":
        cap = a.get("risk_cap")
        r = engine.check_entry(a["symbol"], D(a["per_share"]), bool(a["big"]), day(),
                               D(cap) if cap is not None else None)
        if isinstance(r, Rejection):
            return {"rejected": r.reason}
        shares, reduced, risk = r
        return {"shares": shares, "reduced": reduced, "risk": str(risk)}
    if op == "set_open_risk":
        engine.set_open_risk(a["symbol"], D(a["amount"]))
        return True
    if op == "record_closed_trade":
        engine.record_closed_trade(a["symbol"], D(a["net"]), day(), a.get("ts", 0.0), a.get("source", "app"))
        return True
    if op == "record_costs":
        engine.record_costs(a["symbol"], **{k: (D(v) if k not in ("entries", "exits") else int(v))
                                            for k, v in a.items() if k != "symbol"})
        return True
    if op == "status":
        return engine.status(a.get("symbol"))
    if op == "limits":
        return {k: str(v) for k, v in engine.limits.__dict__.items()}
    if op == "is_locked":
        return engine.is_locked(a.get("symbol"))
    raise ValueError(f"unknown op {op}")


async def serve(cfg, stop: asyncio.Event | None = None) -> None:
    engine = RiskEngine(cfg)
    lock = asyncio.Lock()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while line := await reader.readline():
                try:
                    req = json.loads(line)
                    async with lock:
                        res = _dispatch(engine, req["op"], req.get("args", {}))
                    out = {"ok": True, "result": res}
                except Exception as e:  # noqa: BLE001 - report every failure to the caller
                    out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                writer.write((json.dumps(out) + "\n").encode())
                await writer.drain()
        finally:
            writer.close()

    s = cfg.risk.service
    server = await asyncio.start_server(handle, s.host, int(s.port))
    async with server:
        if stop is None:
            await server.serve_forever()
        else:
            await stop.wait()


# ------------------------------------------------------------------ clients
class LocalRiskClient:
    """In-process client (tests, simulator, demo). Same interface as RemoteRiskClient."""

    def __init__(self, engine: RiskEngine):
        self.engine = engine

    @property
    def available(self) -> bool:
        return self.engine.healthy

    def start_day(self, today: dt.date, net_liq: Decimal) -> Limits:
        return self.engine.start_day(today, net_liq)

    def limits(self) -> Limits:
        return self.engine.limits

    def check_entry(self, symbol, per_share, big, today, risk_cap=None):
        return self.engine.check_entry(symbol, per_share, big, today, risk_cap)

    def set_open_risk(self, symbol, amount):
        self.engine.set_open_risk(symbol, amount)

    def record_closed_trade(self, symbol, net, today, ts=0.0, source="app"):
        self.engine.record_closed_trade(symbol, net, today, ts, source)

    def record_costs(self, symbol, **kw):
        self.engine.record_costs(symbol, **kw)

    def is_locked(self, symbol=None) -> bool:
        return self.engine.is_locked(symbol)

    def status(self, symbol=None) -> dict:
        return self.engine.status(symbol)


class RemoteRiskClient:
    """Talks to the risk service. Blocking, with a short timeout; every failure fails closed."""

    def __init__(self, cfg, outbox_path: str | Path = "data/risk_outbox.jsonl"):
        s = cfg.risk.service
        self.addr = (s.host, int(s.port))
        self.timeout = float(s.timeout_s)
        self.outbox = Path(outbox_path)
        self.outbox.parent.mkdir(parents=True, exist_ok=True)
        self._sock: socket.socket | None = None
        self._buf = b""
        self._last_limits: Limits | None = None

    def _call(self, op: str, **args):
        if self._sock is None:
            self._sock = socket.create_connection(self.addr, timeout=self.timeout)
            self._buf = b""
        try:
            self._sock.sendall((json.dumps({"op": op, "args": args}, default=str) + "\n").encode())
            while b"\n" not in self._buf:
                chunk = self._sock.recv(65536)
                if not chunk:
                    raise ConnectionError("risk service closed the connection")
                self._buf += chunk
            line, self._buf = self._buf.split(b"\n", 1)
        except Exception:
            self._close()
            raise
        resp = json.loads(line)
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error"))
        return resp["result"]

    def _close(self):
        if self._sock:
            try:
                self._sock.close()
            finally:
                self._sock = None

    # -- outbox: loss/cost reports that must not be lost
    def _pending(self) -> list[dict]:
        if not self.outbox.exists():
            return []
        return [json.loads(l) for l in self.outbox.read_text().splitlines() if l.strip()]

    def _flush(self) -> bool:
        pending = self._pending()
        if not pending:
            return True
        done = 0
        try:
            for item in pending:
                self._call(item["op"], **item["args"])
                done += 1
        except Exception:
            pass
        rest = pending[done:]
        self.outbox.write_text("".join(json.dumps(i) + "\n" for i in rest))
        return not rest

    def _durable(self, op: str, **args):
        args = json.loads(json.dumps(args, default=str))
        with self.outbox.open("a") as f:
            f.write(json.dumps({"op": op, "args": args}) + "\n")
        self._flush()

    # -- interface
    @property
    def available(self) -> bool:
        try:
            self._call("status")
            return self._flush()
        except Exception:
            return False

    def start_day(self, today, net_liq):
        r = self._call("start_day", today=today.isoformat(), net_liq=str(net_liq))
        self._last_limits = Limits(**{k: D(v) for k, v in r.items()})
        return self._last_limits

    def limits(self) -> Limits:
        try:
            r = self._call("limits")
            self._last_limits = Limits(**{k: D(v) for k, v in r.items()})
        except Exception:
            if self._last_limits is None:
                raise
        return self._last_limits     # kill keeps working on the last known limits

    def check_entry(self, symbol, per_share, big, today, risk_cap=None):
        try:
            if not self._flush():
                return Rejection("risk engine has undelivered loss reports: entries blocked")
            r = self._call("check_entry", symbol=symbol, per_share=str(per_share), big=big,
                           today=today.isoformat(), risk_cap=None if risk_cap is None else str(risk_cap))
        except Exception as e:
            return Rejection(f"risk engine unreachable ({e.__class__.__name__}): entries blocked")
        if "rejected" in r:
            return Rejection(r["rejected"])
        return r["shares"], r["reduced"], D(r["risk"])

    def set_open_risk(self, symbol, amount):
        try:
            self._call("set_open_risk", symbol=symbol, amount=str(amount))
        except Exception:
            self._durable("set_open_risk", symbol=symbol, amount=str(amount))

    def record_closed_trade(self, symbol, net, today, ts=0.0, source="app"):
        self._durable("record_closed_trade", symbol=symbol, net=str(net), today=today.isoformat(),
                      ts=ts, source=source)

    def record_costs(self, symbol, **kw):
        self._durable("record_costs", symbol=symbol, **{k: str(v) for k, v in kw.items()})

    def is_locked(self, symbol=None) -> bool:
        try:
            return bool(self._call("is_locked", symbol=symbol))
        except Exception:
            return True       # unsure => locked

    def status(self, symbol=None) -> dict:
        try:
            return self._call("status", symbol=symbol)
        except Exception as e:
            return {"healthy": False, "error": str(e)}


def main() -> None:
    ap = argparse.ArgumentParser(description="Trading Assistant risk engine service")
    ap.add_argument("--config")
    args = ap.parse_args()
    asyncio.run(serve(load_config(args.config)))


if __name__ == "__main__":
    main()
