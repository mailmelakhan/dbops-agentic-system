"""Turn raw CloudWatch values into the denominators the percentage thresholds use."""

from __future__ import annotations

import logging
import re
from functools import cache
from importlib import resources

import yaml

log = logging.getLogger(__name__)

GIB = 1024**3
_MEM = r"\{\s*DBInstanceClassMemory\s*/\s*(\d+)\s*\}"
_FORMULA = re.compile(rf"^{_MEM}$")
_LEAST = re.compile(rf"^LEAST\(\s*{_MEM}\s*,\s*(\d+)\s*\)$", re.IGNORECASE)


@cache
def _table() -> dict[str, float]:
    text = resources.files("health_analytics").joinpath("class_memory.yaml").read_text(encoding="utf-8")
    return yaml.safe_load(text) or {}


def class_memory_bytes(instance_class: str) -> int | None:
    gib = _table().get(instance_class)
    if gib is None:
        log.warning("unknown instance class %r: no memory figure", instance_class)
        return None
    return int(gib * GIB)


def max_connections(raw: str | None, memory_bytes: int | None) -> int | None:
    """Resolve a max_connections parameter value; None when unknown (never guess)."""
    if raw is None:
        return None
    s = raw.strip()
    if s.isdigit():
        return int(s)
    m = _FORMULA.match(s)
    cap = None
    if not m:
        m = _LEAST.match(s)
        if not m:
            return None
        cap = int(m.group(2))
    divisor = int(m.group(1))
    if memory_bytes is None or divisor == 0:
        return None
    value = memory_bytes // divisor
    return min(value, cap) if cap is not None else value


def storage_capacity_bytes(allocated_gib: int, max_allocated_gib: int | None) -> int:
    gib = max_allocated_gib if max_allocated_gib and max_allocated_gib > allocated_gib else allocated_gib
    return gib * GIB
