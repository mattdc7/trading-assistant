"""Risk Engine as a separate process: fail closed when it can't be reached (SPEC §3 Robustness)."""
import asyncio
import datetime as dt
import socket
import threading
import time
from decimal import Decimal as Dec

from engine.models import Rejection
from engine.risk import service

DAY = dt.date(2026, 12, 14)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_remote_client_round_trip_and_fail_closed(cfg, tmp_path):
    port = free_port()
    cfg = cfg.with_overrides({"risk": {"state_db": str(tmp_path / "svc.sqlite"),
                                       "service": {"port": port, "timeout_s": 0.5}}})
    loop = asyncio.new_event_loop()
    stop = asyncio.Event()
    t = threading.Thread(target=lambda: loop.run_until_complete(service.serve(cfg, stop)), daemon=True)
    t.start()
    client = service.RemoteRiskClient(cfg, tmp_path / "outbox.jsonl")
    for _ in range(50):
        try:
            client.start_day(DAY, Dec("2000"))
            break
        except OSError:
            time.sleep(0.05)
    assert client.check_entry("ABC", Dec("0.28"), False, DAY)[0] == 7
    client.record_closed_trade("ABC", Dec("-10"), DAY)
    r = client.check_entry("ABC", Dec("0.28"), False, DAY)
    assert isinstance(r, Rejection) and "locked" in r.reason

    # service goes away: entries are refused, losses are kept in the outbox
    loop.call_soon_threadsafe(stop.set)
    t.join(2)
    client._close()
    dead = service.RemoteRiskClient(cfg.with_overrides({"risk": {"service": {"port": free_port()}}}),
                                    tmp_path / "outbox.jsonl")
    r = dead.check_entry("XYZ", Dec("0.28"), False, DAY)
    assert isinstance(r, Rejection) and "unreachable" in r.reason
    dead.record_closed_trade("XYZ", Dec("-3"), DAY)
    assert (tmp_path / "outbox.jsonl").read_text().count("record_closed_trade") == 1
    assert dead.is_locked("XYZ") is True
