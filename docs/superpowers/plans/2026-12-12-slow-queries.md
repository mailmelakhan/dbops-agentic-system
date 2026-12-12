# Slow queries and session health (DB Ops part 5) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Show DBAs which statements are slow (fleet-wide list, panel flag, forwardable report) and add three
Performance Insights session signals (blocked sessions, idle open transactions, idle sessions), all without a
database login.

**Architecture:**
- health-analytics' poller reads PI per instance over a **non-overlapping window** since its last stored window
  (≤ 1 h): per-statement stats partitioned by user and by wait, plus total load and session counters. It stores
  them in three new Postgres tables, then aggregates the **last hour** from storage and attaches it to each
  `DbReading` before the existing pure evaluation runs.
- New checks (`slow_queries`, `blocked_sessions`, `open_transactions`) and rules plug into the existing
  `checks.py` / `recommend.py` pipeline, so score, status, `reason` and cluster roll-up work unchanged.
- New read endpoints and a `slow_queries` report read only Postgres. The mock, agent-api's chat tool and the
  Streamlit frontend consume them.

**Tech Stack:** Python 3.12, FastAPI, sync SQLAlchemy 2 Core, Alembic, boto3 (`pi` client), PyYAML, pytest,
Streamlit, uv workspace.

**Spec:** `docs/superpowers/specs/2026-12-12-slow-queries-design.md`. Read it first. Part 4's spec
(`2026-12-05-health-analytics-design.md`) and plan (`docs/superpowers/plans/2026-12-08-health-analytics.md`)
describe the code this part extends.

## Global Constraints

- Everything in part 4's plan's Global Constraints still holds: Python `>=3.12,<3.13`, ruff line length 120,
  `uv run pytest -q` and `uv run ruff check .` green after every task, Core-only SQLAlchemy with
  `dbops_core.schema.JSONType`, UTC-aware timestamps through `dbops_core.db.iso`, the `ApiProblem` error body,
  `CallerDep` on every endpoint, no AWS in tests, stage files by explicit path only.
- **Never read untokenized SQL.** No code requests the `db.sql` dimension group or any `db.sql.*` dimension, and
  nothing calls `get_dimension_key_details`. Only `db.sql_tokenized.*` is read.
- **IAM PI actions are exactly** `pi:GetResourceMetrics`, `pi:DescribeDimensionKeys` and
  `pi:ListAvailableResourceMetrics`, on `arn:aws:pi:*:*:metrics/rds/*`.
- Values fixed by the spec:
  - The window is capped at 1 h. Samples and windows are kept 7 days. `DescribeDimensionKeys` uses `GroupBy.Limit = 25`.
  - `slow_query_ms {warning: 1000, critical: 5000}`, `min_calls_per_hour: 5`, `list_limit: 100`,
    `idle_share_min: 0.5`. `blocked_sessions {5, 20}` and `longest_txn_seconds {300, 900}` become active.
  - The session checks use the **last 5 minutes**: `blocked_sessions` = the median of per-minute values,
    `open_transactions` = the max, idle share = the mean.
  - The report reason cuts statement text to 120 characters. The md report lists up to 25 statements, the panel
    the top 3, and chat the top 5.
  - The list windows are `1h | 24h | 7d` (default `24h`). Sort is `avg_ms_per_call | load_share | calls_per_sec`
    (default `avg_ms_per_call`). The report window is `24h | 7d`.
  - Report kind `slow_queries`. Shortened-text marker: `(text shortened by Performance Insights)`.
  - Check order: `cpu, memory, connections, latency, slow_queries, blocked_sessions, open_transactions, storage,
    status, backups, maintenance, alarms, anomaly`.
- **Correction to spec §9.4 (decided here):** `/fleet/{identifier}/recommendations` returns an array, so it
  can't gain a field. The `sessions` data goes on the `FleetDatabase` row instead, as optional `sessions`: a list
  of `{instance, blocked, blocked_source, idle_in_txn_max_seconds, idle_in_txn_count, idle_share, as_of,
  unavailable_reasons}`. It has one entry for an instance row and one per member for a cluster row, and is null
  without PI. agent-api gets it for free through the fleet row.

## Review Focus

1. **PI on, but no per-statement stats** (for example an engine family outside Postgres and MySQL, or
   `performance_schema` off). The check must be `unknown` with the reason, the instance must appear in
   `/slow-queries`' `unavailable`, and nothing may crash or read as ok. Pinned in Task 6
   (`test_slow_check_unknown_when_stats_unavailable`) and Task 9 (`test_list_reports_unavailable_instances`).
2. **A poll after a long outage, or two polls in the same second.** The window is capped at 1 h, and a
   zero-length window is skipped, never stored. Pinned in Task 8
   (`test_window_capped_after_gap`, `test_zero_length_window_skipped`).
3. **An instance that left the managed set but still has samples.** The list, per-database endpoint and reports
   show only currently managed rows, because samples are joined to present `health_current` rows. Pinned in Task 9
   (`test_list_excludes_unmanaged_instances`).
4. **Statement text containing backticks, pipes, `<`, or newlines.** The md report must not break out of its code
   block, and the panel and page must not render it as markdown or HTML. Pinned in Task 10
   (`test_report_fences_hostile_text`) and Task 13 (`test_statement_text_is_escaped`).
5. **Zero calls or zero total load in a window.** Averages and load share are null, never a `ZeroDivisionError`.
   Pinned in Task 5 (`test_aggregate_zero_calls_and_zero_load`).

---

### Task 1: Configuration

**Files:**
- Modify: `services/health_analytics/src/health_analytics/config.py`
- Modify: `config/health.yaml`
- Test: `services/health_analytics/tests/test_config.py`

**Interfaces:**
- Produces: `THRESHOLD_NAMES` gains `"slow_query_ms"`. `REQUIRED_THRESHOLDS` becomes all eight names.
  `HealthConfig` gains `min_calls_per_hour: int`, `list_limit: int` and `idle_share_min: float`. `health` allows
  the new sections `slow_queries: {min_calls_per_hour, list_limit}` and `pooler: {idle_share_min}`, both required.

- [ ] **Step 1: Write the failing tests**

```python
def test_shipped_config_has_part5_values(cfg):
    assert cfg.thresholds["slow_query_ms"] == Threshold(1000, 5000)
    assert cfg.thresholds["blocked_sessions"] == Threshold(5, 20)
    assert cfg.thresholds["longest_txn_seconds"] == Threshold(300, 900)
    assert (cfg.min_calls_per_hour, cfg.list_limit, cfg.idle_share_min) == (5, 100, 0.5)

@pytest.mark.parametrize("name", ["slow_query_ms", "blocked_sessions", "longest_txn_seconds"])
def test_part5_thresholds_required(tmp_path, name): ...   # remove the key -> ConfigError "health.thresholds.<name>: missing"

def test_idle_share_min_must_be_between_0_and_1(tmp_path): ...  # 1.5 -> ConfigError mentioning "health.pooler.idle_share_min"
def test_unknown_key_in_slow_queries_rejected(tmp_path): ...   # -> "health.slow_queries.foo: unknown key"
```

- [ ] **Step 2: Run them to confirm they fail.** Run `uv run pytest services/health_analytics/tests/test_config.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Extend `load_config` with the new sections, and check `0 < idle_share_min <= 1`.
  Update `config/health.yaml` to the spec §8.1 block. Remove the "part 5 (needs a database login)" comments.
- [ ] **Step 4: Run the tests.** Expect a PASS for `test_config.py` and for the whole `services/health_analytics/tests`.
- [ ] **Step 5: Commit.** `git commit -m "feat(health): part 5 config: slow-query, session and pooler settings"`.

---

### Task 2: Tables (migration `0004`)

**Files:**
- Modify: `libs/dbops_core/src/dbops_core/schema.py`
- Create: `libs/dbops_core/src/dbops_core/migrations/versions/0004_part5.py`
- Test: `libs/dbops_core/tests/test_migrations.py` (it already compares the migrated schema with `schema.metadata`)

**Interfaces:**
- Produces: these tables in `dbops_core.schema`:
  - `slow_query_windows`:
    - columns: `resource_id` str, `window_end` TS (primary key together), `region` str, `identifier` str,
      `cluster` str|null, `engine` str, `window_start` TS, `total_load_aas` float|null, `stats_available` bool,
      `poll_id` int;
    - index on (`region`, `identifier`, `window_end`).
  - `slow_query_statements`:
    - columns: `region`, `resource_id`, `statement_id` (primary key together), `text` Text, `shortened` bool,
      `engine` str, `first_seen` TS, `last_seen` TS.
  - `slow_query_samples`:
    - columns: `resource_id`, `window_end`, `statement_id` (primary key together), `calls` float|null,
      `total_ms` float|null, `rows` float|null, `load_aas` float, `users` JSON, `waits` JSON,
      `no_index_used` float|null;
    - foreign key (`resource_id`, `window_end`) → `slow_query_windows`, on delete cascade;
    - index on (`resource_id`, `window_end`).

- [ ] **Step 1: Write the failing test.** Add `test_part5_tables_exist`, which runs the migrations on sqlite and
  asserts the three table names and the composite primary keys above.
- [ ] **Step 2: Run it.** Run `uv run pytest libs/dbops_core/tests/test_migrations.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Add the tables to `schema.py`, and add `0004_part5.py` (`down_revision = "0003"`)
  creating them, with a downgrade that drops them.
- [ ] **Step 4: Run all `libs/dbops_core/tests`.** Expected: PASS. If `DBOPS_TEST_PG_URL` is set, the Postgres variant also passes.
- [ ] **Step 5: Commit.** `git commit -m "feat(core): migration 0004: slow-query windows, statements and samples"`.

---

### Task 3: PI vocabulary and parsing (pure)

**Files:**
- Create: `services/health_analytics/src/health_analytics/pi_stats.py`
- Modify: `services/health_analytics/src/health_analytics/model.py`
- Test: `services/health_analytics/tests/test_pi_stats.py`

**Interfaces:**
- Produces (in `model.py`):
  - `StatementSample(statement_id: str, text: str, shortened: bool, calls: float | None, total_ms: float | None,
    rows: float | None, load_aas: float, users: list[dict], waits: list[dict], no_index_used: float | None)`.
    `users` is `[{"user", "aas"}]` and `waits` is `[{"wait_event", "aas"}]`, top 5 each, sorted by aas
    descending.
  - `SessionReading(blocked: list[float] | None, blocked_source: Literal["counter", "lock_wait_load"] | None,
    idle_in_txn_max: list[float] | None, idle_in_txn_count: list[float] | None, idle: list[float] | None,
    total: list[float] | None, deadlocks: float | None, row_lock_waits: float | None,
    unavailable: dict[str, str])`. Series are per minute, oldest first. `unavailable` maps a field name to its
    reason.
  - `SlowStat(statement_id, text, shortened, avg_ms_per_call: float | None, calls: float | None,
    calls_per_sec: float | None, rows_per_call: float | None, load_share: float | None, users: list[dict],
    waits: list[dict], no_index_used: float | None)`. This is the aggregate of one instance's statement over a
    window. `users` and `waits` carry `share` instead of `aas`.
  - `DbReading` gains:
    - `resource_id: str | None = None`;
    - `pi_window: tuple[datetime, datetime] | None = None`;
    - `pi_samples: list[StatementSample]`;
    - `pi_total_load: float | None = None`;
    - `stats_available: bool = False`;
    - `sessions: SessionReading | None = None`;
    - `slow_hour: list[SlowStat]`, filled by the poller.
- Produces (in `pi_stats.py`):
  - `engine_family(engine: str) -> Literal["postgres", "mysql"] | None`: `postgres` and `aurora-postgresql` map
    to postgres; `mysql`, `mariadb` and `aurora-mysql` map to mysql; anything else maps to None.
  - `STAT_METRICS: dict[family, dict[str, str]]`: the keys `calls_per_sec`, `ms_per_call`, `rows_per_call` and
    (MySQL only) `no_index_used_per_call`, each mapped to the PI `AdditionalMetrics` name.
  - `COUNTERS: dict[family, dict[str, list[str]]]`: each signal mapped to its ordered fallback list of counter
    names (spec §6.6).
  - `LOCK_WAIT_PREFIXES = ("synch/cond/innodb/row_lock_wait", "wait/lock/")`.
  - `parse_statements(users_resp: dict, waits_resp: dict, family: str | None, window_seconds: float) ->
    tuple[list[StatementSample], bool]`. The bool says whether stats were present.
  - `parse_counters(metric_list: list[dict], family: str | None, available: set[str]) -> SessionReading`.
  - `counter_queries(family: str | None, available: set[str]) -> list[dict]`: the `MetricQueries` entries,
    always starting with `{"Metric": "db.load.avg"}`. For MySQL it adds
    `{"Metric": "db.load.avg", "GroupBy": {"Group": "db.wait_event", "Limit": 10}}`.

- [ ] **Step 1: Verify the PI names.** Use the AWS documentation pages "SQL statistics for Aurora PostgreSQL /
  Aurora MySQL" and "... for RDS for PostgreSQL / MySQL / MariaDB" (the AWS docs MCP `search_documentation`
  tool), plus "Detailed Database Metrics" (`USER_PerfInsights_Counters`) for both the RDS and Aurora user guides.
  - Fill in `STAT_METRICS` and `COUNTERS`, with a comment above each giving the doc URL.
  - Where a name differs between RDS and Aurora, list both in the fallback order.
  - Spec §6.4 and §6.6 list the expected names. Treat a mismatch with the docs as a finding to report in the
    task's summary, not something to guess around.
- [ ] **Step 2: Write the failing tests.** Use the response shapes from the PI API reference. Each key's
  `Partitions` list lines up with the response's `PartitionKeys`.

```python
def test_engine_family():
    assert [engine_family(e) for e in ("postgres", "aurora-postgresql", "mysql", "mariadb", "aurora-mysql",
                                       "sqlserver-se")] == ["postgres", "postgres", "mysql", "mysql", "mysql", None]

def test_parse_postgres_statement_with_stats_users_and_waits():
    samples, stats = parse_statements(USERS_RESP_PG, WAITS_RESP_PG, "postgres", 300)
    s = samples[0]
    assert stats is True
    assert s.calls == pytest.approx(2.0 * 300)            # calls_per_sec 2.0 over 300 s
    assert s.total_ms == pytest.approx(600 * 150.0)       # ms_per_call 150
    assert s.users[0] == {"user": "orders_svc", "aas": pytest.approx(0.8)}
    assert s.waits[0]["wait_event"] == "Lock:transactionid"

def test_parse_without_stats_keeps_load_users_waits():
    samples, stats = parse_statements(USERS_RESP_NO_STATS, WAITS_RESP_PG, "postgres", 300)
    assert stats is False and samples[0].calls is None and samples[0].load_aas > 0

def test_shortened_detected():  # a statement ending in "..." or at the response's length cap -> shortened=True
def test_mysql_no_index_used():  # sum_no_index_used_per_call 1.0 -> no_index_used == calls
def test_unknown_family_gives_no_stats(): ...
def test_parse_counters_postgres_fallback_to_blocked_transactions():
    r = parse_counters(METRICS_BLOCKED_TXN_ONLY, "postgres", {"db.Transactions.blocked_transactions.avg"})
    assert r.blocked_source == "counter" and r.blocked == [3, 4, 5, 6, 7]

def test_parse_counters_mysql_lock_wait_load():
    r = parse_counters(METRICS_MYSQL_GROUPED, "mysql", AVAILABLE_MYSQL)
    assert r.blocked_source == "lock_wait_load" and r.blocked[-1] == pytest.approx(2.5)  # row_lock_wait + wait/lock
    assert "idle_in_txn_max" in r.unavailable

def test_missing_counter_is_unavailable_not_zero():
    r = parse_counters(METRICS_EMPTY, "postgres", set())
    assert r.blocked is None and r.idle is None and "blocked" in r.unavailable
```

- [ ] **Step 3: Run them.** Run `uv run pytest services/health_analytics/tests/test_pi_stats.py -q`. Expected: FAIL.
- [ ] **Step 4: Implement `pi_stats.py` and the model additions.**
  - Counter metric names carry a statistic suffix: request `<name>.avg`, except `db.Concurrency.deadlocks` and
    `db.Locks.innodb_deadlocks`, which use `.sum`.
  - The waits response's `Partitions` give aas per wait event. Users and waits are ranked by aas and the top 5
    kept.
- [ ] **Step 5: Run the tests.** Expected: PASS.
- [ ] **Step 6: Commit.** `git commit -m "feat(health): PI statement and counter parsing for Postgres and MySQL"`.

---

### Task 4: FakePI and the AWS reader

**Files:**
- Modify: `libs/dbops_core/tests/dbops_core_testing/fakes_aws.py` (`FakePI`)
- Modify: `services/health_analytics/src/health_analytics/aws.py`
- Modify: `services/health_analytics/iam-policy.json`
- Modify: `services/health_analytics/tests/test_iam_policy.py`
- Test: `services/health_analytics/tests/test_aws_reader.py`

**Interfaces:**
- Consumes: Task 3's parsers and model fields.
- Produces:
  - `AwsReader.read_region(region, dbs, now, pi_since: dict[str, datetime] | None = None) -> dict[Key, DbReading]`.
    `pi_since` maps `DbiResourceId` to the last stored `window_end`.
  - For each PI-enabled instance it sets `resource_id`, `pi_window` (or None when the window is zero-length),
    `pi_samples`, `pi_total_load`, `stats_available` and `sessions`.
  - `r.pi` keeps its part 4 meaning for `enabled` and `unavailable`. `r.pi.statements` is no longer set by the
    reader (Task 8 fills it from storage).
  - The reader keeps a 24-hour in-memory cache of `ListAvailableResourceMetrics(MetricTypes=["db"])` per
    `(region, resource_id)`.
- Produces (fake): `FakePI.set_statements(resource_id, statements: list[dict])`, where each dict is
  `{id, text, load, stats: dict | None, users: dict[str, float], waits: dict[str, float]}`;
  `FakePI.set_counters(resource_id, series: dict[str, list[float]])`;
  `FakePI.list_available_resource_metrics(**kw)`; and `FakePI.calls`, which records `(op, kwargs)`.
  `describe_dimension_keys` honours `PartitionBy` and `AdditionalMetrics`. `get_resource_metrics` returns one
  `MetricList` entry per query, including grouped ones. `set_load` keeps working for part 4's tests.

- [ ] **Step 1: Write the failing tests** in `test_aws_reader.py`:

```python
def test_pi_window_starts_at_last_stored_end(reader, fake_pi):
    out = reader.read_region("us-east-1", [DB], NOW, pi_since={"db-ABC": NOW - timedelta(minutes=5)})
    assert out[KEY].pi_window == (NOW - timedelta(minutes=5), NOW)

def test_pi_window_capped_at_one_hour(...):        # since = NOW - 3h -> window starts NOW - 1h
def test_pi_window_first_poll_is_last_hour(...):   # no since -> NOW - 1h
def test_zero_length_window_reads_nothing(...):    # since == NOW -> pi_window None, no PI calls made
def test_statement_calls_use_tokenized_group_limit_25_and_partitions(fake_pi, ...):
    groups = [kw["GroupBy"] for op, kw in fake_pi.calls if op == "describe_dimension_keys"]
    assert all(g == {"Group": "db.sql_tokenized", "Limit": 25} for g in groups)
    assert {kw["PartitionBy"]["Group"] for op, kw in fake_pi.calls if op == "describe_dimension_keys"} == \
        {"db.user", "db.wait_event"}

def test_never_requests_untokenized_sql(fake_pi, ...):
    assert not any("db.sql" == kw.get("GroupBy", {}).get("Group") for _, kw in fake_pi.calls)
    assert not any(op == "get_dimension_key_details" for op, _ in fake_pi.calls)

def test_available_metrics_cached_for_a_day(...):  # two reads 1 h apart -> one list call; 25 h apart -> two
def test_only_available_counters_requested(...)
def test_pi_not_authorized_still_unavailable_not_incomplete(...)  # part 4 R23 behaviour kept
def test_pi_error_marks_data_incomplete(...)
```

- [ ] **Step 2: Run them.** Run `uv run pytest services/health_analytics/tests/test_aws_reader.py -q`. Expected: FAIL.
- [ ] **Step 3: Extend `FakePI` and implement the reader.**
  - Replace `_pi_reading` with `_pi_window_reading(pi, region, resource_id, engine, start, end) -> None`, which
    fills the reading. It makes two `describe_dimension_keys` calls and one `get_resource_metrics` call
    (`PeriodInSeconds=60`).
  - `AdditionalMetrics` comes from `STAT_METRICS[family]` and is omitted when the family is None.
  - Keep `PI_TOP = 5` for Task 8's use.
- [ ] **Step 4: Update IAM.**
  - Add `pi:ListAvailableResourceMetrics` to the PI statement in `iam-policy.json`, and
    `"pi:ListAvailableResourceMetrics": "list_available_resource_metrics"` to `CODE_CALLS`.
  - Add `test_pi_actions_are_exactly_three`, asserting the three PI actions named in Global Constraints.
- [ ] **Step 5: Run all of `services/health_analytics/tests`.** Expected: PASS. Update part 4 reader tests only where
  they asserted the old one-hour `describe_dimension_keys` call.
- [ ] **Step 6: Commit.** `git commit -m "feat(health): read PI statement stats, waits, users and session counters per window"`.

---

### Task 5: Sample store and aggregation

**Files:**
- Create: `services/health_analytics/src/health_analytics/slowq_store.py`
- Test: `services/health_analytics/tests/test_slowq_store.py`

**Interfaces:**
- Consumes: Task 2's tables and Task 3's `StatementSample` / `SlowStat`.
- Produces:
  - `last_window_ends(conn) -> dict[str, datetime]`: maps `resource_id` to its max `window_end`.
  - `write_window(conn, reading: DbReading, poll_id: int) -> None`. It does nothing when `reading.pi_window` is
    None. Otherwise it inserts the window row, upserts the statements (`last_seen`, and `text`/`shortened` only on
    first sight), and inserts the samples.
  - `aggregate(conn, *, start: datetime, end: datetime, resource_ids: list[str] | None = None) ->
    dict[str, list[SlowStat]]`: per `resource_id`, using spec §7.2's formulas. Windows overlapping `[start, end]`
    count in full.
  - `merge_by_text(stats: dict[str, list[SlowStat]], names: dict[str, str]) -> list[tuple[SlowStat, list[str]]]`:
    the cluster merge for reports. It sums `calls`, `total_ms`, `rows` and the load numerators, recomputes the
    averages, and lists instance names, sorted.
  - `instances_without_data(conn, *, start, end, resource_ids: list[str]) -> dict[str, str]`: maps
    `resource_id` to a reason, `"no samples in window"` or `"statement statistics unavailable"`.
  - `prune(conn, now: datetime) -> int`: deletes windows older than 7 days (samples cascade) and statements whose
    `last_seen` is older than 7 days.

- [ ] **Step 1: Write the failing tests:**

```python
def test_aggregate_two_windows(engine):
    # w1: calls 100, total_ms 10_000, load 0.5/total 2.0, 300 s; w2: calls 300, total_ms 90_000, load 1.5/total 2.0, 300 s
    s = aggregate(conn, start=T0, end=T0 + 600s)["db-A"][0]
    assert s.avg_ms_per_call == pytest.approx(100_000 / 400)
    assert s.calls_per_sec == pytest.approx(400 / 600)
    assert s.load_share == pytest.approx((0.5*300 + 1.5*300) / (2.0*300 + 2.0*300))

def test_aggregate_zero_calls_and_zero_load(engine):  # Review Focus 5 -> avg/rows None, load_share None, no error
def test_users_and_waits_combined_top5_with_shares(engine)
def test_statement_text_kept_from_first_sighting(engine)
def test_merge_by_text_sums_members(engine):  # same text, different ids on two members -> one row, instances listed
def test_instances_without_data_reasons(engine)
def test_prune_keeps_seven_days(engine):  # window_end 7d+1s old deleted with its samples; 7d-1s kept
```

- [ ] **Step 2: Run them.** Run `uv run pytest services/health_analytics/tests/test_slowq_store.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Do the sums in Python over the selected rows; ≤ 7 days × 288 windows × 25
  statements per instance is small. Use `pg_insert ... on_conflict_do_update` on Postgres and the sqlite
  equivalent, the way `routes.refresh` already does.
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(health): store and aggregate slow-query samples"`.

---

### Task 6: Checks

**Files:**
- Modify: `services/health_analytics/src/health_analytics/checks.py`
- Modify: `services/health_analytics/src/health_analytics/poller.py` (`_payload` / `evaluate` / `evaluate_cluster` add `sessions`)
- Test: `services/health_analytics/tests/test_checks.py`, `services/health_analytics/tests/test_poller.py`

**Interfaces:**
- Consumes: `DbReading.slow_hour`, `sessions`, `stats_available`, `pi`, and `HealthConfig`.
- Produces:
  - `CHECK_ORDER` in the Global Constraints order.
  - `slow_queries_check(r, cfg) -> CheckResult`, `blocked_sessions_check(r, cfg) -> CheckResult` and
    `open_transactions_check(r, cfg) -> CheckResult`, all called from `run_checks` in `CHECK_ORDER` order.
    `cluster_checks` picks them up by name, giving the worst member with an `<member>: ` prefix.
  - `sessions_entry(r: DbReading, now: datetime) -> dict | None`: the per-instance `sessions` entry from Global
    Constraints.
  - The payload gains `"sessions"`: `[entry]` for an instance, the members' entries for a cluster, or None when
    no entries exist.

- [ ] **Step 1: Write the failing tests:**

```python
def test_slow_check_levels(cfg):
    r = reading(slow_hour=[stat(avg=6200, calls=40, users=[{"user": "orders_svc", "share": 1.0}],
                                text="SELECT * FROM orders WHERE id = ?")])
    c = slow_queries_check(r, cfg)
    assert c.level == "critical" and c.value == 6200
    assert c.evidence.startswith("Slow statement: 6.2 s per call, 40 calls in the last hour, user orders_svc: SELECT")

def test_slow_check_ignores_rare_statements(cfg):   # calls 4 (< 5) at 9000 ms -> ok
def test_slow_check_unknown_when_stats_unavailable(cfg):  # Review Focus 1: evidence names the reason
def test_slow_check_unknown_when_pi_off(cfg)
def test_slow_evidence_text_cut_to_120(cfg)
def test_blocked_median_ignores_single_spike(cfg):  # [0, 0, 30, 0, 0] -> ok
def test_blocked_three_of_five_warns(cfg):          # [6, 7, 0, 8, 0] -> median 6 -> warning
def test_blocked_mysql_wording(cfg):                # blocked_source lock_wait_load -> "Sessions waiting on locks: ..."
def test_open_txn_max_over_5_min(cfg):              # [10, 950, 20, ...] -> critical, "Transaction idle and open for 950 s"
def test_open_txn_unknown_on_mysql(cfg):            # evidence "Performance Insights has no transaction-age counter for MySQL"
def test_missing_counter_unknown_never_ok(cfg)
def test_check_order_matches_spec():
    assert CHECK_ORDER == ("cpu", "memory", "connections", "latency", "slow_queries", "blocked_sessions",
                           "open_transactions", "storage", "status", "backups", "maintenance", "alarms", "anomaly")
```

In `test_poller.py`, add `test_cluster_payload_sessions_one_per_member` and `test_sessions_none_without_pi`.

- [ ] **Step 2: Run them.** Run `uv run pytest services/health_analytics/tests/test_checks.py services/health_analytics/tests/test_poller.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - Use the last 5 points of each per-minute series.
  - `slow_queries_check` takes the highest `avg_ms_per_call` among statements with `calls >= min_calls_per_hour`.
  - Evidence formats are spec §8.2, §8.4 and §8.5, with values formatted through the existing `_shown` and `_bound`.
- [ ] **Step 4: Run all of `services/health_analytics/tests`.** Expected: PASS. Part 4's scoring and reason tests
  stay unchanged, because the new checks are `unknown` on readings without PI.
- [ ] **Step 5: Commit.** `git commit -m "feat(health): slow_queries, blocked_sessions and open_transactions checks"`.

---

### Task 7: Recommendations

**Files:**
- Modify: `services/health_analytics/src/health_analytics/recommend.py`
- Test: `services/health_analytics/tests/test_recommend.py`

**Interfaces:**
- Consumes: Task 6's checks and `DbReading.slow_hour` / `sessions`.
- Produces: titles `SLOW = "Review slow statement with the owning team"`, `BLOCKING = "Find the blocking session"`
  and `OPEN_TXN = "Review transactions left open"`, each with a `_SUGGESTED` text taken verbatim from spec §8.3,
  §8.4 and §8.5. For `SLOW`, `<user>` is replaced by the top user of the worst statement. `_pooler` takes
  `(reading, checks, cfg)`.

- [ ] **Step 1: Write the failing tests:**

```python
def test_slow_rec_up_to_three_statements(cfg)       # 4 slow statements -> evidence for 3, severity = check level
def test_slow_rec_mentions_no_index_on_mysql(cfg)   # "ran without an index"
def test_slow_rec_suggested_action_names_user(cfg)  # "...team that owns user orders_svc."
def test_blocking_rec_lists_lock_waiting_statements(cfg)  # statements whose waits include Lock:* ranked by lock aas
def test_open_txn_rec_evidence(cfg)
def test_pooler_needs_idle_share(cfg):
    assert _pooler(reading(idle=[400]*5, total=[480]*5), checks(connections=80), cfg)["evidence"][-1] == \
        "Idle sessions: 400 of 480 (83%, last 5 min, Performance Insights)"
def test_pooler_quiet_when_busy(cfg)                # idle share 0.2 -> None
def test_pooler_unknown_idle_still_fires(cfg)       # evidence "Idle sessions: unknown (<reason>)"
def test_no_part4_placeholder_line(cfg)             # "Idle-session count not checked until part 5" never appears
```

- [ ] **Step 2: Run them.** Run `uv run pytest services/health_analytics/tests/test_recommend.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Add the three rules to `recommendations()`. `merge_cluster` already handles new
  titles.
- [ ] **Step 4: Run all of `services/health_analytics/tests`.** Expected: PASS. Update part 4 pooler tests for the
  new evidence line.
- [ ] **Step 5: Commit.** `git commit -m "feat(health): slow-statement, blocking, open-transaction rules; pooler checks idle sessions"`.

---

### Task 8: Poller wiring

**Files:**
- Modify: `services/health_analytics/src/health_analytics/poller.py`
- Test: `services/health_analytics/tests/test_poller.py`, `services/health_analytics/tests/test_poller_postgres.py`

**Interfaces:**
- Consumes: `slowq_store.last_window_ends`, `write_window`, `aggregate`, `prune`; `AwsReader.read_region(...,
  pi_since=...)`; `PI_TOP`.
- Produces: in `_read_and_evaluate`, in this order:
  1. read `pi_since` with `last_window_ends`;
  2. read AWS;
  3. in one transaction, `write_window` for every reading;
  4. `aggregate` the last hour for all PI resource IDs, set `r.slow_hour`, and set `r.pi.statements` to the top
     `PI_TOP` entries by `load_share` as `(text[:500], share)`, so part 4's rules see an hour;
  5. `evaluate_all`.

  After `_write`, `prune(conn, now)` runs in its own transaction, still under the poller lock. A `write_window`
  failure for one instance marks that reading `data_incomplete` and doesn't fail the poll.

- [ ] **Step 1: Write the failing tests:**

```python
def test_second_poll_window_starts_where_first_ended(engine, ...)
def test_window_capped_after_gap(engine, ...)        # Review Focus 2: clock jumps 3 h -> window = last hour
def test_zero_length_window_skipped(engine, ...)     # Review Focus 2: two polls at the same instant -> one window row
def test_high_cpu_evidence_uses_last_hour_statements(engine, ...)  # 12 stored windows -> top 5 across the hour
def test_slow_statement_flags_panel(engine, ...)     # stored slow statement -> row status WARNING, reason "Slow statement: ..."
def test_prune_runs_after_poll(engine, ...)
```

Add `test_poll_writes_samples_on_postgres` to `test_poller_postgres.py`, which is skipped without `DBOPS_TEST_PG_URL`.

- [ ] **Step 2: Run them.** Run `uv run pytest services/health_analytics/tests/test_poller.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** as described in Interfaces.
- [ ] **Step 4: Run all of `services/health_analytics/tests`.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(health): poller stores PI windows and evaluates the last hour"`.

---

### Task 9: Contract, mock and list endpoints

The mock's route-coverage test requires the contract and the mock to change together, so this task changes the
contract, the mock and the real endpoints in one go.

**Files:**
- Modify: `contracts/health-analytics.yaml`
- Modify: `mock_backend/src/mock_backend/routes_health.py`, `mock_backend/src/mock_backend/seed.py`
- Modify: `services/health_analytics/src/health_analytics/routes.py`
- Create: `services/health_analytics/src/health_analytics/slowq_routes.py`
- Test: `services/health_analytics/tests/test_slowq_routes.py`, `mock_backend/tests/test_health_routes.py`

**Interfaces:**
- Contract:
  - New schemas `SlowStatement` (spec §9.1 fields) and `SessionsEntry` (the Global Constraints shape).
  - `FleetDatabase.sessions`, optional and nullable, an array of `SessionsEntry`.
  - `GET /slow-queries` with the spec §9.1 query parameters, returning `{as_of, window_start, window_end, rows,
    unavailable}`; 401 and 503.
  - `GET /fleet/{identifier}/slow-queries`, which also accepts `region` and `kind`; 404, 409 and 503.
  - `POST /reports/slow-queries` (used by Task 10, declared now): body `{identifier?, region?, kind?, env?,
    window}`; 202 `{report_id}`; 400.
- Produces:
  - `slowq_routes.router`, included in the app.
  - `list_rows(conn, *, window: str, sort: str, filters: dict, limit: int, now: datetime) -> dict`, shared by both
    GET endpoints and by Task 10.
  - Rows include only instances whose `health_current` row is present (`missing_since_poll IS NULL`), either as an
    instance row or as a member of a present cluster. `env` comes from the fleet row.
- Mock: the three routes with seeded data, and `sessions` on two seeded fleet rows.

- [ ] **Step 1: Write the failing tests:**

```python
def test_list_default_window_24h_sorted_by_avg(client, seeded)        # contract-checked with ContractChecker
def test_list_sort_and_filters(client, seeded)                        # sort=load_share, env, engine, region, identifier
def test_list_min_calls_default_scales_with_window(client, seeded)    # 24h -> 5*24 calls minimum
def test_list_limit_applies(client, seeded)                           # list_limit rows max
def test_list_excludes_unmanaged_instances(client, seeded)            # Review Focus 3
def test_list_reports_unavailable_instances(client, seeded)           # Review Focus 1
def test_list_stale_is_503(client)                                    # no successful poll -> 503 stale
def test_fleet_slow_queries_cluster_one_row_per_member(client, seeded)
def test_fleet_slow_queries_unmanaged_404(client)
def test_bad_window_400(client)                                       # window=2h -> 400
def test_fleet_row_has_sessions(client, seeded)
```

  In the mock, add `test_mock_slow_queries_conform` and `test_mock_fleet_sessions_conform`. The existing
  `test_mock_routes_equal_contract_paths` must pass.
- [ ] **Step 2: Run them.** Run `uv run pytest services/health_analytics/tests/test_slowq_routes.py mock_backend/tests -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the contract, the mock routes and seed data, and `slowq_routes.py`. Reuse
  `routes._fresh_as_of` for staleness and `rows.resolve` for the identifier. Move both to a shared helper only if
  importing them would be circular.
- [ ] **Step 4: Run `uv run pytest -q`** (the whole repo, because the frontend tests validate the mock against
  contracts). Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(health): /slow-queries endpoints, sessions on fleet rows, contract and mock"`.

---

### Task 10: The slow-query report

**Files:**
- Create: `services/health_analytics/src/health_analytics/slowq_report.py`
- Modify: `services/health_analytics/src/health_analytics/slowq_routes.py`
- Modify: `contracts/agent-api.yaml` (`Report.kind` enum adds `slow_queries`), `mock_backend/src/mock_backend/reports.py` if it validates kinds
- Test: `services/health_analytics/tests/test_slowq_report.py`

**Interfaces:**
- Consumes: `list_rows` and `slowq_store.merge_by_text`.
- Produces:
  - `title(identifier: str | None, env: str | None, window: str) -> str`: `"Slow queries: <identifier> (<window>)"`
    or `"Slow queries: env <env> (<window>)"`.
  - `build_slow_report(conn, *, identifier, region, kind, env, window, now) -> dict[str, str]`, returning
    `{"md": ..., "csv": ...}`.
  - `POST /reports/slow-queries` creates the report through `dbops_core.reports.create_report(kind="slow_queries")`
    and builds it on a thread, as `start_fleet_report` does. It returns 400 when neither `identifier` nor `env` is
    given, and 404 for an unmanaged identifier.

- [ ] **Step 1: Write the failing tests:**

```python
def test_report_requires_identifier_or_env(client)              # 400 bad_request
def test_report_instance_md_has_header_and_statements(engine)   # database, window, as-of; up to 25 statements worst first
def test_report_marks_shortened_text(engine)                    # "(text shortened by Performance Insights)"
def test_report_cluster_merges_members(engine)                  # one row per text, "Ran on: db-1, db-2"
def test_report_env_merges_per_cluster(engine)
def test_report_csv_one_row_per_statement(engine)
def test_report_fences_hostile_text(engine)                     # Review Focus 4: text with ``` and | stays inside its fence
def test_report_stored_with_kind_and_creator(client)            # reports row kind slow_queries, created_by caller
```

- [ ] **Step 2: Run them.** Run `uv run pytest services/health_analytics/tests/test_slowq_report.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Fence each statement with a run of backticks one longer than the longest run inside
  it. The note on the numbers is one fixed sentence: "Averages over the window from Performance Insights; text has
  literal values replaced by ?."
- [ ] **Step 4: Run `uv run pytest -q`.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(health): slow-query report (md, csv) for an instance, cluster or env"`.

---

### Task 11: Chat (agent-api)

**Files:**
- Modify: `services/agent_api/src/agent_api/health_client.py`, `services/agent_api/src/agent_api/tools.py`,
  `services/agent_api/src/agent_api/prompt.py`
- Test: `services/agent_api/tests/test_health_client.py` (or the existing tool tests that cover `get_database_health`)

**Interfaces:**
- Produces: `HealthClient.database_health(...)` returns `{"database", "recommendations", "slow_statements"}`.
  `slow_statements` is the first 5 rows of `GET /fleet/{identifier}/slow-queries?window=1h`, or `[]` when that
  call fails, so health still answers. `sessions` arrives inside `database`. The tool's docstring adds "slow
  statements and session counts", and the prompt gains the spec §10 line.

- [ ] **Step 1: Write the failing tests:** `test_database_health_includes_top5_slow_statements`,
  `test_slow_statements_failure_degrades_to_empty`, and `test_prompt_mentions_slow_questions`.
- [ ] **Step 2: Run them.** Run `uv run pytest services/agent_api/tests -q -k "health or prompt"`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run `uv run pytest services/agent_api/tests -q`.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent-api): get_database_health returns slow statements and sessions"`.

---

### Task 12: Frontend, the Slow queries page

**Files:**
- Modify: `frontend/src/dbops_frontend/api/health.py`, `frontend/src/dbops_frontend/navigation.py`
- Create: `frontend/src/dbops_frontend/views/slow_queries.py`
- Test: `frontend/tests/test_slow_queries_view.py`, `frontend/tests/test_api_clients.py`

**Interfaces:**
- Produces:
  - `HealthApi.slow_queries(window="24h", sort="avg_ms_per_call", **filters) -> dict`
  - `HealthApi.fleet_slow_queries(identifier, region=None, kind=None, window="1h") -> dict`
  - `HealthApi.start_slow_query_report(*, identifier=None, region=None, kind=None, env=None, window="24h") -> str`
  - The page is registered as `"slow_queries": st.Page(slow_queries.render, title="Slow queries", icon="🐢",
    url_path="slow-queries")` between approvals and audit. A `?database=<identifier>` query parameter pre-selects
    the database filter.

- [ ] **Step 1: Write the failing tests** using Streamlit `AppTest` against the mock, as the existing view tests do:
  - `test_page_lists_rows_with_window_and_as_of`
  - `test_window_and_sort_selectors_change_request`
  - `test_row_expander_shows_full_text_waits_users_no_index`
  - `test_unavailable_listed_below_table`
  - `test_generate_report_for_selected_db_or_env`
  - `test_stale_shows_unavailable_state`
  - `test_level_word_not_colour_only` (`⚠ warning` / `⛔ critical`)
  - `test_query_param_preselects_database`
- [ ] **Step 2: Run them.** Run `uv run pytest frontend/tests/test_slow_queries_view.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Statement text is rendered only with `st.code(text, language="sql")`, never with
  markdown.
- [ ] **Step 4: Run `uv run pytest frontend/tests -q`.** Expected: PASS. `test_architecture.py` stays green: the new
  view doesn't use the executor.
- [ ] **Step 5: Commit.** `git commit -m "feat(frontend): Slow queries page"`.

---

### Task 13: Frontend, panel expansion

**Files:**
- Modify: `frontend/src/dbops_frontend/views/fleet_panel.py`
- Test: `frontend/tests/test_fleet_panel.py`

**Interfaces:**
- Consumes: `HealthApi.fleet_slow_queries` and the fleet row's `sessions`.
- Produces: in the row expansion, after Recommendations:
  - a "Slow statements (last hour)" section with the top 3, each showing time per call, calls and the first line
    of text, plus a page link to `slow-queries?database=<identifier>`;
  - a "Sessions" line per entry: `Blocked {n} · idle in transaction {count} (longest {s} s) · idle {pct}%`. Unknown
    values show `n/a`, with the reason as help text. A cluster gets one line per member, prefixed with the member
    name.

- [ ] **Step 1: Write the failing tests:**
  - `test_expansion_shows_top3_slow_statements`
  - `test_expansion_slow_section_degrades_on_error` (health down: a caption, not a crash)
  - `test_sessions_line_formats_and_na`
  - `test_cluster_sessions_one_line_per_member`
  - `test_statement_text_is_escaped` (Review Focus 4: text with `**`, `<b>` and a pipe renders literally)
- [ ] **Step 2: Run them.** Run `uv run pytest frontend/tests/test_fleet_panel.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Use the existing `md_inline` / `_safe_line` helpers for text, and `st.page_link` for
  the link.
- [ ] **Step 4: Run `uv run pytest -q`.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(frontend): slow statements and session numbers in the panel expansion"`.

---

### Task 14: README and final check

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Write the README.**
  - Add a "Part 5: slow queries and session health" section with: what it shows; PI prerequisites per engine
    (`pg_stat_statements`, `performance_schema`); the new config keys; the added IAM action; the Slow queries page
    and report; and the known limits copied from spec §12.
  - Update the intro to "parts 1-5" and link the spec.
  - Remove any "until part 5" wording.
- [ ] **Step 2: Run the final checks.** Run `uv run pytest -q && uv run ruff check .`. Expected: all pass, ruff
  clean. Also run `grep -rn "until part 5\|needs a database login" services config` and expect no output.
- [ ] **Step 3: Commit.** `git commit -m "docs: README for part 5"`.
