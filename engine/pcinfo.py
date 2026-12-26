"""Read-only check of this PC's memory, processor and free disk space, taken each time the engine starts
(trader request 2026-12-26: to judge whether a built-in backtester fits). Saved to data/pc_info.json only;
nothing is sent anywhere and nothing on the PC is changed."""
from __future__ import annotations

import ctypes
import datetime as dt
import json
import logging
import os
import platform
import shutil
import sys
from pathlib import Path

log = logging.getLogger("engine.pcinfo")
GB = 1024 ** 3


def _memory() -> tuple[float | None, float | None]:
    """Total and available RAM in GB, or None where it can't be read."""
    try:
        if sys.platform == "win32":
            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = MS()
            m.dwLength = ctypes.sizeof(MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                return m.ullTotalPhys / GB, m.ullAvailPhys / GB
            return None, None
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                info[k] = int(v.split()[0]) * 1024
        return info["MemTotal"] / GB, info.get("MemAvailable", info.get("MemFree", 0)) / GB
    except Exception:
        return None, None


def _cpu_name() -> str:
    name = platform.processor()
    if sys.platform == "win32":
        try:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
            name = winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
        except Exception:
            pass
    return name or platform.machine()


def _drives() -> list[dict]:
    paths = [f"{d}:\\" for d in "CD"] if sys.platform == "win32" else ["/"]
    here = str(Path(__file__).resolve().anchor)
    if here and here not in paths:
        paths.append(here)
    out = []
    for p in paths:
        try:
            u = shutil.disk_usage(p)
        except OSError:
            continue
        out.append({"drive": p.rstrip("\\"), "total_gb": round(u.total / GB, 1), "free_gb": round(u.free / GB, 1),
                    "app_here": p == here})
    return out


def collect() -> dict:
    total, avail = _memory()
    return {
        "checked": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "ram_total_gb": None if total is None else round(total, 1),
        "ram_free_gb": None if avail is None else round(avail, 1),
        "cpu": _cpu_name(),
        "cores": os.cpu_count(),
        "os": f"{platform.system()} {platform.release()}",
        "python": platform.python_version(),
        "drives": _drives(),
    }


def check(data_dir: str | Path = "data") -> dict | None:
    """Take the reading, save it, log one line. Never raises: a failed check must not stop the engine."""
    try:
        info = collect()
        d = Path(data_dir)
        d.mkdir(parents=True, exist_ok=True)
        (d / "pc_info.json").write_text(json.dumps(info, indent=1))
        disks = ", ".join(f"{x['drive']} {x['free_gb']:g} of {x['total_gb']:g} GB free" for x in info["drives"])
        log.info("PC check: RAM %s GB (%s GB free), %s cores, %s; %s",
                 info["ram_total_gb"], info["ram_free_gb"], info["cores"], info["cpu"], disks)
        return info
    except Exception as e:  # pragma: no cover
        log.warning("PC check failed: %s", e)
        return None


def last(data_dir: str | Path = "data") -> dict | None:
    try:
        return json.loads((Path(data_dir) / "pc_info.json").read_text())
    except (OSError, ValueError):
        return None
