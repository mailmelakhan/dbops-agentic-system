"""Shared dataclasses used by the health analysis modules, the AWS reader and the poller."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Literal

from dbops_core.scope import ScopedDb

Level = Literal["ok", "warning", "critical", "unknown"]


@dataclass(frozen=True)
class CheckResult:
    name: str
    level: Level
    evidence: str | None = None
    value: float | None = None
    threshold: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> CheckResult:
        return cls(name=d["name"], level=d["level"], evidence=d.get("evidence"),
                   value=d.get("value"), threshold=d.get("threshold"))


@dataclass(frozen=True)
class PiReading:
    enabled: bool
    # (statement text <= 500 chars, share of DB load 0-1), most loaded first
    statements: list[tuple[str, float]] = field(default_factory=list)
    # PI is on but its read failed (R23: NotAuthorizedException, e.g. a customer-managed KMS key; or an AWS error)
    unavailable: bool = False

    @property
    def max_share(self) -> float:
        return max((share for _, share in self.statements), default=0.0)


@dataclass
class DbReading:
    """Everything read about one database for one poll. Metric keys: cpu, memory_bytes, connections,
    read_latency_ms, write_latency_ms, commit_latency_ms, free_storage_bytes."""

    db: ScopedDb
    status: str
    instance_class: str | None
    engine: str
    env: str
    allocated_gib: int | None = None
    max_allocated_gib: int | None = None
    backup_retention: int | None = None
    latest_restorable: datetime | None = None
    forced_maintenance_due: datetime | None = None
    pi: PiReading | None = None
    class_memory_bytes: int | None = None
    max_connections: int | None = None
    minute: dict[str, list[float]] = field(default_factory=dict)  # last hour, 1-min, oldest first
    hourly: dict[str, list[float]] = field(default_factory=dict)  # trailing window hourly means, last = latest
    daily_used_bytes: list[float] = field(default_factory=list)
    hourly_used_bytes: list[float] = field(default_factory=list)
    alarms: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
