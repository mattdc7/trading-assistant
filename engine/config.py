"""Config loader. Every number lives in config/default.yaml (SPEC §0.3).

Floats are converted to Decimal (via their text form) so money math is exact.
An optional override file can be layered on top of the defaults.
"""
from __future__ import annotations

import copy
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "config" / "default.yaml"


def _to_decimal(v: Any) -> Any:
    if isinstance(v, float):
        return Decimal(str(v))
    if isinstance(v, dict):
        return {k: _to_decimal(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_to_decimal(x) for x in v]
    return v


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Config(dict):
    """dict with attribute access: cfg.risk.pct.daily_max_loss"""

    def __getattr__(self, name: str) -> Any:
        try:
            v = self[name]
        except KeyError as e:
            raise AttributeError(name) from e
        return Config(v) if isinstance(v, dict) and not isinstance(v, Config) else v

    def with_overrides(self, over: dict) -> "Config":
        return Config(_merge(self, _to_decimal(over)))


def load_config(override_path: str | Path | None = None, overrides: dict | None = None) -> Config:
    with open(DEFAULT_PATH) as f:
        data = _to_decimal(yaml.safe_load(f))
    if override_path:
        with open(override_path) as f:
            data = _merge(data, _to_decimal(yaml.safe_load(f) or {}))
    if overrides:
        data = _merge(data, _to_decimal(overrides))
    return Config(data)
