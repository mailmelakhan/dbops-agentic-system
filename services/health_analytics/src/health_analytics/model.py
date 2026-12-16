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


@dataclass(frozen=True)
class StatementSample:
    """One tokenized statement over one PI window. users: [{"user", "aas"}], waits: [{"wait_event", "aas"}], top 5
    each, aas descending. Stats are None when PI gave no per-statement stats for this engine."""

    statement_id: str
    text: str
    shortened: bool
    calls: float | None
    total_ms: float | None
    rows: float | None
    load_aas: float
    users: list[dict] = field(default_factory=list)
    waits: list[dict] = field(default_factory=list)
    no_index_used: float | None = None


@dataclass(frozen=True)
class SessionReading:
    """PI session counters over the last 5 minutes (the reader cuts them to that span whatever the sample window).
    Series are per minute, oldest first, and deadlocks/row_lock_waits are sums over the same 5 minutes; None when PI
    doesn't report the counter, with the reason in `unavailable` (field name -> reason). A missing counter never reads
    as zero."""

    blocked: list[float] | None = None
    blocked_source: Literal["counter", "lock_wait_load"] | None = None
    idle_in_txn_max: list[float] | None = None
    idle_in_txn_count: list[float] | None = None
    idle: list[float] | None = None
    total: list[float] | None = None
    deadlocks: float | None = None
    row_lock_waits: float | None = None
    unavailable: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SlowStat:
    """One instance's statement aggregated over a window. users/waits carry "share" (0-1) instead of "aas"."""

    statement_id: str
    text: str
    shortened: bool
    avg_ms_per_call: float | None
    calls: float | None
    calls_per_sec: float | None
    rows_per_call: float | None
    load_share: float | None
    users: list[dict] = field(default_factory=list)
    waits: list[dict] = field(default_factory=list)
    no_index_used: float | None = None
    # numerators/denominator behind load_share, users and waits (sums of aas x seconds), for merging members
    load_num: float | None = None
    load_den: float | None = None
    user_num: dict[str, float] = field(default_factory=dict)
    wait_num: dict[str, float] = field(default_factory=dict)

    @property
    def calls_per_hour(self) -> float | None:
        """The call rate as calls per hour (calls_per_sec x 3600). Filters and "N calls in the last hour" use this,
        never the summed `calls`: every window overlapping a period counts in full, so a 1 h backfill window keeps
        adding its whole hour of calls while it still overlaps."""
        return None if self.calls_per_sec is None else self.calls_per_sec * 3600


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
    minute: dict[str, list[float]] = field(default_factory=dict)  # last hour, 1-min, oldest first (checks use the recent_window tail)
    hourly: dict[str, list[float]] = field(default_factory=dict)  # trailing window hourly means, last = latest
    daily_used_bytes: list[float] = field(default_factory=list)
    hourly_used_bytes: list[float] = field(default_factory=list)
    alarms: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    resource_id: str | None = None  # DbiResourceId, PI's identifier
    pi_window: tuple[datetime, datetime] | None = None
    pi_samples: list[StatementSample] = field(default_factory=list)
    pi_total_load: float | None = None  # mean db.load.avg over pi_window
    stats_available: bool = False
    sessions: SessionReading | None = None
    slow_hour: list[SlowStat] = field(default_factory=list)  # filled by the poller
