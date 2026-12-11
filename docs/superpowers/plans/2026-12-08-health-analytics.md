# Health-analytics (DB Ops part 4) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the mock's fleet data with a real `health-analytics` service. It polls managed RDS and Aurora
databases through AWS, scores them, forecasts storage, flags baseline anomalies, produces evidence-backed
recommendations, keeps its own `dbops-*` CloudWatch alarms in step with the managed set, and turns alarm state
changes (EventBridge → SQS) into instant panel updates and SNS alerts, with a cooldown.

**Architecture:**
- A new workspace package `services/health_analytics` built like the executor: FastAPI plus three threads in the
  lifespan (poller, alarm reconciler, alert worker). Shared code comes from `dbops_core`.
- The analysis is **pure functions** over a `DbReading` (config → denominators → baseline/forecast → checks →
  score → recommendations). AWS reads sit in one collector module. Pure code is tested without fakes; the
  collector, reconciler and alert worker are tested with the in-memory AWS fakes.
- All state lives in Postgres (migration `0003`): `health_current` is the single source for `/fleet`, alarms and
  recommendations. The alert worker updates it in place between polls.

**Tech Stack:** Python 3.12, FastAPI, sync SQLAlchemy 2 Core, Alembic, psycopg 3, boto3 (`adaptive` retries),
PyYAML, pytest, uv workspace, Docker Compose, CloudFormation (YAML, long-form intrinsics).

**Spec:** `docs/superpowers/specs/2026-12-05-health-analytics-design.md`. Read it first. Part 3's spec
(`2026-12-03-executor-design.md`) and plan (`docs/superpowers/plans/2026-12-03-executor.md`) show the patterns
this part copies: `settings.py`/`check_profiles`, `main.py`/`app.py` lifespan threads, `/healthz`, `aws.py` error
classification, `dbops_core_testing.fakes_rds.FakeRds`, the conftest fixtures, and the IAM policy test.

## Global Constraints

**Runtime and code style**
- Python `>=3.12,<3.13`; ruff line length 120. `uv run pytest -q` and `uv run ruff check .` are green after every task.
- Sync SQLAlchemy 2 Core, no ORM. JSON columns use `dbops_core.schema.JSONType`. Timestamps are timezone-aware UTC,
  serialised with `dbops_core.db.iso`.
- New tables go into `dbops_core/schema.py` **and** migration `0003`; `test_migrations.py` must stay green.

**API conventions**
- Error body `{"error": {"code", "message"}}` via `dbops_core.errors.ApiProblem`. Every endpoint except
  `/healthz` requires `X-DBOps-User` and `X-DBOps-Service-Token` (`dbops_core.identity.CallerDep`).
- New codes: `409 ambiguous`, `503 stale`, `404 not_found`, `429 rate_limited` (existing).

**AWS**
- No test calls AWS. Use the fakes in `libs/dbops_core/tests/dbops_core_testing/` (Task 4).
- boto3 clients use `Config(retries={"mode": "adaptive"})`. Reuse `executor.aws`'s error-classification idea:
  credential errors are reported as credential errors, never as "AWS unreachable" (spec §6).
- The service's **only** AWS writes: `PutMetricAlarm`/`DeleteAlarms`/`TagResource` on alarms named `dbops-*`
  (and anomaly-detector calls if Task 1 shows they're needed), `sqs:DeleteMessage`/`ChangeMessageVisibility`,
  `sns:Publish`. **No RDS write of any kind.**
- Alarm names: `dbops-<region>-<kind>-<identifier>-<metric>-<level>`, metric ∈ `cpu, memory, connections,
  read-latency, write-latency, commit-latency, storage`, level ∈ `warning, critical, anomaly`. Over 255 chars,
  the identifier part becomes `h<first 16 hex of sha256(identifier)>`.
- Alarm tags: `dbops:managed-by=health-analytics`, `dbops:database=<identifier>`.

**Values fixed by the spec**
- Poll every `HEALTH_POLL_SECONDS` (default 300). Staleness: newest successful poll older than `3 ×` that → `503 stale`.
- `/refresh` limit: once per 60 s, held in Postgres.
- Sub-scores `ok=100, warning=65, critical=25`, `unknown` not counted. Score = min, 100 when none.
- Alerts: user `health-analytics`, actions `alert.fired` / `alert.resolved`, `tool` = metric, `database` = the
  alarm's database identifier. Reconciler guard audit action: `alarms.delete_skipped`.
- Cooldown key is **(database, metric, level)**, whatever the state (spec §7.8 "my call"; §14's "per (…, state)"
  wording is superseded by §7.8).
- `env` is `"untagged"` when the `DBOPS_ENV_TAG_KEY` tag (default `env`) is missing.
- Storage units: GiB (`1024**3`), rounded to 2 decimals. Latency is ms everywhere outside the raw alarm thresholds.

**Working-tree hygiene**
- Stage files by explicit path only, never `git add -A` / `git add .`. Never commit `pgdata/`, `.env`, or a
  published 5432 port in compose. If `docker-compose.yml` or `.gitignore` have uncommitted user edits when Task 15
  starts, use the stash dance from part 3's plan (its Task 13).

## Review Focus

1. **Fresh start, before the first successful poll.** `/fleet` and `/fleet/summary` must return `503 stale`
   ("no successful poll yet"), never `200` with an empty list (the panel would say "No databases yet").
   Pinned in Task 12 (`test_fleet_before_first_poll_is_stale`).
2. **A database with no datapoints** (just created, stopped, or a metric CloudWatch doesn't publish for it).
   Every metric check is `unknown` with no crash, the score ignores them, and no recommendation fires on missing
   data. Pinned in Task 6 (`test_empty_series_gives_unknown`) and Task 7 (`test_no_rule_fires_on_missing_data`).
3. **A database whose reads failed (`data_incomplete`) or whose denominators are unknown.** The reconciler must
   neither delete its alarms nor rewrite them with missing thresholds; it skips alarms it can't compute and keeps
   the rest. Pinned in Task 10 (`test_incomplete_db_keeps_its_alarms`, `test_unknown_memory_skips_memory_alarms`).
4. **A `dbops-*` alarm the service didn't create** (no `dbops:managed-by=health-analytics` tag) or one whose
   name is hashed. Deletion decisions come from tags, not name parsing, and an untagged `dbops-*` alarm is never
   deleted. Pinned in Task 10 (`test_untagged_dbops_alarm_is_left_alone`, `test_hashed_name_round_trip`).
5. **Odd SQS messages**: malformed JSON, an `INSUFFICIENT_DATA` transition, or an alarm whose database has since
   left the managed set. Malformed → not deleted (goes to the DLQ after the queue's max receives); non-ALARM/OK
   → deleted with nothing recorded; unknown database → recorded, audited and published, but no panel update.
   Pinned in Task 11.

---

## File structure

```
services/health_analytics/                 new workspace package "health-analytics"
  pyproject.toml, requirements.lock, Dockerfile, iam-policy.json
  src/health_analytics/
    settings.py      HealthSettings, load_settings, check_settings, check_profiles
    config.py        HealthConfig + load_config (validated health.yaml)
    class_memory.yaml, denominators.py      class memory, max_connections formula, storage capacity
    model.py         DbReading, PiReading, CheckResult, Level (shared dataclasses)
    baseline.py, forecast.py               pure maths
    checks.py        run_checks, cluster_checks
    scoring.py       score, panel_status, reason, rescore_row
    recommend.py     recommendations
    aws.py           client factories, is_credential_error, AwsReader (RDS + CloudWatch + PI reads)
    poller.py        Poller: one cycle → health_current + health_polls; cycle_lock
    rows.py          health_current read/write helpers, identifier resolution
    alarms.py        desired_alarms, alarm_name, Reconciler, CLI dbops-health-reconcile
    alerts.py        parse_event, AlertWorker
    reports.py       fleet-health md/csv builder
    routes.py, app.py, main.py
  tests/             conftest.py + test_*.py per module
config/health.yaml                          the user's values (spec §6)
infra/health-alerts.yaml                    one-time CFN template (EventBridge rule, SQS + DLQ, SNS)
libs/dbops_core/src/dbops_core/schema.py    + health_current, health_polls, alerts, refresh_requests
libs/dbops_core/src/dbops_core/migrations/versions/0003_part4.py
libs/dbops_core/tests/dbops_core_testing/fakes_aws.py   FakeCloudWatch, FakePI, FakeSQS, FakeSNS
libs/dbops_core/tests/dbops_core_testing/fakes_rds.py   + parameters, pending maintenance, storage/PI fields
services/agent_api/src/agent_api/routes_reports.py      replaces fleet_bridge.py (Postgres only)
services/agent_api/src/agent_api/health_client.py       get_database_health's HTTP client
scripts/spikes/spike_health.py, scripts/smoke_health.py
```

---

### Task 1: Real-AWS spikes (spec §15)

Throwaway checks; results gate Tasks 8, 10 and 11. Not part of pytest.

**Files:**
- Create: `scripts/spikes/spike_health.py`
- Modify: `scripts/spikes/README.md` (a "health" section), spec §15 (record results)

- [ ] **Step 1: Write `spike_health.py`** with subcommands, all on profile `default`, region `us-east-1`, every
  resource tagged `dbops:spike=true`:
  - `up` / `down`: reuse `spike_rds.py up` resources (one db.t4g.micro Postgres with PI on, one Aurora cluster);
    `down` deletes them plus every `dbops-spike-*` alarm, the spike rule, queue and topic, and prints `nothing left`.
  - `anomaly`: `PutMetricAlarm` named `dbops-spike-anomaly` with metrics `m1` (CPUUtilization, Average, 60 s) and
    `ad1 = ANOMALY_DETECTION_BAND(m1, 3)`, `ThresholdMetricId="ad1"`, `ComparisonOperator=GreaterThanUpperThreshold`,
    **without** `PutAnomalyDetector`. Print success or the error; then `iam simulate-custom-policy` for the
    actions it used.
  - `events`: deploy a minimal rule (`source=aws.cloudwatch`, `detail-type=CloudWatch Alarm State Change`,
    `detail.alarmName` prefix `dbops-spike-`) → SQS; `set-alarm-state` to ALARM then OK; print the two raw
    messages received.
  - `pi`: `describe_dimension_keys` (`db.load.avg`, group `db.sql_tokenized`, limit 5) and `get_resource_metrics`
    for total `db.load.avg` over the last hour, on the PI instance and on a PI-disabled one; print the identifier
    used (`DbiResourceId`) and both responses.
  - `params`: `describe_db_parameters` filtered to `max_connections` for the Postgres instance and an Aurora member;
    print `ParameterValue` raw.
  - `aurora-metrics`: `list_metrics` for `FreeLocalStorage`, `CommitLatency`, `VolumeBytesUsed`; print which
    dimension (`DBInstanceIdentifier` / `DBClusterIdentifier`) each appears with.
- [ ] **Step 2: Run** `up`, each check, then `down`. Expected: `down` ends with `nothing left`.
- [ ] **Step 3: Record results in spec §15** (one short paragraph per item, plus the raw EventBridge `detail`
  JSON and the PI response shapes). Note in particular: (1) whether `PutAnomalyDetector` and its IAM actions are
  needed; (2) the `detail` field paths Task 11 parses; (3) the PI share formula Task 8 uses; (4) the exact
  `max_connections` formula strings for Task 5's tests. **Stop and tell the user** if any result contradicts the
  spec's design (for example anomaly alarms impossible without extra writes outside `dbops-*`).
- [ ] **Step 4: Commit** `scripts/spikes/spike_health.py scripts/spikes/README.md` and the spec:
  `chore: health-analytics spikes and results`.

---

### Task 2: Package skeleton, settings and config

**Files:**
- Create: `services/health_analytics/pyproject.toml` (copy executor's; name `health-analytics`, packages
  `src/health_analytics`, add console script `dbops-health-reconcile = "health_analytics.alarms:main"`),
  `src/health_analytics/{__init__,settings,config}.py`, `config/health.yaml` (spec §6 verbatim),
  `tests/conftest.py`, `tests/test_settings.py`, `tests/test_config.py`
- Modify: root `pyproject.toml` (workspace member, dev dep, source, testpath `services/health_analytics/tests`)

**Interfaces:**
- Produces:
  - `HealthSettings` (frozen): `database_url, users_file: Path, service_token, scope_tag_key, scope_tag_value,
    aws_regions: tuple[str, ...], env_tag_key, poll_seconds: int, queue_urls: dict[str, str], topic_arn: str,
    config_path: Path`
  - `load_settings(env: Mapping[str, str]) -> HealthSettings` — defaults as in executor plus `DBOPS_ENV_TAG_KEY=env`,
    `HEALTH_POLL_SECONDS=300`, `DBOPS_HEALTH_CONFIG=/config/health.yaml`; `HEALTH_ALERTS_QUEUE_URLS` parsed from
    `region=url,region=url` (whitespace stripped; a malformed pair raises `ValueError` naming it).
  - `check_settings(s: HealthSettings) -> None` — `RuntimeError` naming each region in `aws_regions` missing from
    `queue_urls`, or an empty `topic_arn`. Called by `main.py` only, so tests can build partial settings.
  - `check_profiles(env) -> None` — skip on ECS/EKS (same env vars as executor); else `HEALTH_AWS_PROFILE` must be
    set and differ from both `AGENT_API_AWS_PROFILE` and `EXECUTOR_AWS_PROFILE`.
  - `Threshold(warning: float, critical: float, direction: Literal["above", "below"] = "above",
    anomaly_band: float | None = None)`; `HealthConfig(thresholds: dict[str, Threshold], window_days: int,
    min_hours: int, sigma: float, fit_days: int, alert_days_to_full: int, period_seconds: int,
    datapoints_to_alarm: int, evaluation_periods: int, cooldown_minutes: int)`
  - `load_config(path: Path) -> HealthConfig`; `ConfigError(ValueError)`.
  - conftest fixtures (mirroring executor's): `users_file`, `settings` (sqlite `DATABASE_URL`, `config_path` →
    repo `config/health.yaml`), `engine` (runs `upgrade`), `cfg` (loaded `HealthConfig`).

- [ ] **Step 1: Write failing tests.**
  - `test_settings.py`: `test_queue_urls_parsed` (`"us-east-1=https://q1, eu-west-1=https://q2"` → dict);
    `test_malformed_queue_pair_rejected`; `test_check_settings_names_missing_region` (regions `us-east-1,eu-west-1`,
    one URL → message contains `eu-west-1`); `test_profiles_must_differ` (parametrised: equal to agent-api's,
    equal to executor's, unset → `RuntimeError`; distinct → ok; `AWS_CONTAINER_CREDENTIALS_RELATIVE_URI` set → ok).
  - `test_config.py`: `test_shipped_config_loads` (`cpu_pct` = `Threshold(70, 85, "above", 3)`,
    `freeable_mem_pct.direction == "below"`, `cooldown_minutes == 10`, `datapoints_to_alarm == 3`);
    `test_unknown_key_rejected` (`health.thresholds.cpu_pct.warnng`); `test_missing_level_rejected`;
    `test_wrong_order_rejected` (above with warning 90 > critical 85; below with warning 10 < critical 20) —
    each `ConfigError` whose message names the key path; `test_part5_thresholds_accepted`.
- [ ] **Step 2: Run** `uv run pytest services/health_analytics/tests -q`. Expected: FAIL (import errors).
- [ ] **Step 3: Implement.** `load_config` walks the YAML against a fixed key set (no jsonschema dependency
  needed); known threshold names are the seven in spec §6. Run `uv lock`.
- [ ] **Step 4: Run** the tests. Expected: PASS. Run `uv run ruff check .`.
- [ ] **Step 5: Commit** the files above plus `pyproject.toml uv.lock`: `feat(health): package, settings and config`.

---

### Task 3: Schema and migration `0003`

**Files:**
- Modify: `libs/dbops_core/src/dbops_core/schema.py`, `libs/dbops_core/tests/test_migrations.py`
- Create: `libs/dbops_core/src/dbops_core/migrations/versions/0003_part4.py`

**Interfaces:**
- Produces (in `dbops_core.schema`):
  - `health_current`: PK (`region`, `kind`, `identifier`); `parent_cluster` str null (set on Aurora members);
    `fleet_row` bool (true for standalone instances and clusters, false for members); `payload` JSON (the
    `FleetDatabase` dict); `checks` JSON (list of `CheckResult` dicts); `recommendations` JSON; `alarms` JSON
    (list of contract `Alarm` dicts plus `level`); `inputs` JSON (alarm inputs, Task 10); `polled_at` TS;
    `missing_since_poll` int null; `updated_at` TS.
  - `health_polls`: `id` int PK autoincrement, `started_at`, `ended_at` null, `ok` bool null, `error` text null,
    `db_count` int null. Index on `started_at`.
  - `alerts`: `id` int PK autoincrement, `sqs_message_id` str **unique**, `region`, `alarm_name`, `database` str,
    `metric`, `level`, `state`, `previous_state`, `at` TS, `reason` text, `published` bool default false,
    `published_at` TS null, `created_at` TS. Index on (`database`, `metric`, `level`, `created_at`).
  - `refresh_requests`: `id` int PK (always 1), `last_at` TS.

- [ ] **Step 1: Write failing test** `test_migration_0003_tables`: after `upgrade(url)` on sqlite, the four tables
  exist with the columns above, `alerts.sqs_message_id` is unique, and `downgrade` to `0002` drops them.
- [ ] **Step 2: Run** `uv run pytest libs/dbops_core/tests/test_migrations.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the tables and the migration (`down_revision` = 0002's revision id).
- [ ] **Step 4: Run** the dbops_core tests. Expected: PASS (and the existing metadata-vs-migration test, if
  present, still passes).
- [ ] **Step 5: Commit**: `feat(core): health-analytics tables (migration 0003)`.

---

### Task 4: AWS fakes

**Files:**
- Create: `libs/dbops_core/tests/dbops_core_testing/fakes_aws.py`, `libs/dbops_core/tests/test_fakes_aws.py`
- Modify: `libs/dbops_core/tests/dbops_core_testing/fakes_rds.py`, `libs/dbops_core/tests/test_fakes_rds.py`

**Interfaces:**
- Produces:
  - `FakeRds` additions: `add_instance(..., allocated_gib=100, max_allocated_gib=None, backup_retention=7,
    latest_restorable=None, pi_enabled=False, parameter_group="default.postgres16", tags=...)` populating
    `AllocatedStorage`, `MaxAllocatedStorage`, `BackupRetentionPeriod`, `LatestRestorableTime`,
    `PerformanceInsightsEnabled`, `DbiResourceId` (`db-<IDENT UPPER>`), `DBParameterGroups`;
    `set_parameter(group, name, value)` + `describe_db_parameters(DBParameterGroupName, Filters?)` (paginated);
    `add_pending_action(arn, action, forced_apply_date)` + `describe_pending_maintenance_actions(Filters?)`.
    Cluster items gain `BackupRetentionPeriod` and `LatestRestorableTime`.
  - `FakeCloudWatch(region)`:
    - `put_series(namespace, metric, dimensions: dict, points: list[tuple[datetime, float]])`;
      `get_metric_data(MetricDataQueries, StartTime, EndTime, NextToken?)` returns per query id the points in
      range, bucketed to the query's `Period` with its `Stat` (Average/Maximum/Minimum), newest first like AWS;
      pages of `page_size` (default 500) results; asserts ≤ 500 queries per call.
    - Alarms: `put_metric_alarm(**kw)` (stores kw, state `INSUFFICIENT_DATA`), `delete_alarms(AlarmNames)`,
      `describe_alarms(AlarmNamePrefix?, NextToken?)` → `MetricAlarms` (paginated), `tag_resource`,
      `list_tags_for_resource(ResourceARN)`, `set_alarm_state(AlarmName, StateValue, StateReason)`,
      `put_anomaly_detector` / `delete_anomaly_detector` (recorded).
    - `calls: list[tuple[str, dict]]` and `fail_next(op, code)` like `FakeRds`.
  - `FakePI`: `set_load(resource_id, total: float, statements: list[tuple[str, float]])`, `disable(resource_id)`;
    `describe_dimension_keys` / `get_resource_metrics` responding in the shapes Task 1 recorded (PI-disabled →
    the error Task 1 recorded).
  - `FakeSQS`: `send(queue_url, body: str) -> message_id`; `receive_message(QueueUrl, WaitTimeSeconds,
    MaxNumberOfMessages)` returns un-deleted, visible messages with `MessageId`, `ReceiptHandle`, `Body`;
    `delete_message`; `change_message_visibility`; `make_visible()` for redelivery tests; `deleted: set[str]`.
  - `FakeSNS`: `publish(TopicArn, Subject, Message)` appends to `published`; `fail_next(code)`.

- [ ] **Step 1: Write failing tests** `test_fakes_aws.py`: GetMetricData averages 1-min points into hourly
  buckets; paging returns a `NextToken` past 500 results; `describe_alarms` honours the prefix; `set_alarm_state`
  changes `StateValue`; SQS redelivers a received-but-undeleted message after `make_visible()`; SNS `fail_next`
  raises `ClientError`. `test_fakes_rds.py`: `test_parameters_and_pending_actions`.
- [ ] **Step 2: Run** `uv run pytest libs/dbops_core/tests -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the fakes.
- [ ] **Step 4: Run.** Expected: PASS, and executor tests still PASS (`uv run pytest services/executor -q`).
- [ ] **Step 5: Commit**: `test(core): CloudWatch, PI, SQS and SNS fakes`.

---

### Task 5: Denominators and the shared model

**Files:**
- Create: `services/health_analytics/src/health_analytics/{model,denominators}.py`,
  `src/health_analytics/class_memory.yaml`, `tests/test_denominators.py`
- Modify: `services/health_analytics/pyproject.toml` (include `class_memory.yaml` in the wheel)

**Interfaces:**
- Produces (`model.py`):
  - `Level = Literal["ok", "warning", "critical", "unknown"]`
  - `CheckResult(name: str, level: Level, evidence: str | None = None, value: float | None = None,
    threshold: float | None = None)` with `to_dict()` / `from_dict()`.
  - `PiReading(enabled: bool, statements: list[tuple[str, float]])` — (text ≤ 500 chars, share of load 0–1),
    most loaded first; `max_share` property (0.0 when empty).
  - `DbReading` (mutable dataclass): `db: ScopedDb`; `status: str`; `instance_class: str | None`; `engine: str`;
    `env: str`; `allocated_gib: int | None`; `max_allocated_gib: int | None`; `backup_retention: int | None`;
    `latest_restorable: datetime | None`; `forced_maintenance_due: datetime | None`; `pi: PiReading | None`;
    `class_memory_bytes: int | None`; `max_connections: int | None`;
    `minute: dict[str, list[float]]` (last hour, 1-min, oldest first);
    `hourly: dict[str, list[float]]` (trailing window hourly means, oldest first, last = latest hour);
    `daily_used_bytes: list[float]`, `hourly_used_bytes: list[float]` (oldest first);
    `alarms: list[dict]`; `errors: list[str]`.
    Metric keys: `cpu`, `memory_bytes`, `connections`, `read_latency_ms`, `write_latency_ms`,
    `commit_latency_ms`, `free_storage_bytes`.
- Produces (`denominators.py`):
  - `class_memory_bytes(instance_class: str) -> int | None` (from `class_memory.yaml`: `{class: GiB}`; unknown →
    `None` and a `log.warning`).
  - `max_connections(raw: str | None, memory_bytes: int | None) -> int | None` — a plain integer string → int;
    a formula `{DBInstanceClassMemory/N}` → `memory_bytes // N`; also support the forms Task 1 recorded
    (e.g. `LEAST({DBInstanceClassMemory/9531392},5000)`); anything else or missing memory → `None`.
  - `storage_capacity_bytes(allocated_gib: int, max_allocated_gib: int | None) -> int` — `max_allocated_gib`
    when set and larger, else `allocated_gib`, × `1024**3`.

- [ ] **Step 1: Write failing tests**: `test_known_class_memory` (`db.t4g.micro` → 1 GiB, `db.r6g.large` → 16 GiB);
  `test_unknown_class_is_none`; `test_max_connections_plain` (`"100"` → 100); `test_max_connections_formula`
  (`"{DBInstanceClassMemory/9531392}"` with 1 GiB → 112); `test_max_connections_formula_needs_memory` (memory
  `None` → `None`); `test_max_connections_least` (the Task 1 string); `test_capacity_with_autoscaling`
  (100, 500 → 500 GiB in bytes); `test_capacity_without` (100, None → 100 GiB).
- [ ] **Step 2: Run** `uv run pytest services/health_analytics/tests/test_denominators.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Seed `class_memory.yaml` from the AWS instance-class table (t3, t4g, m5, m6g, m6i,
  m7g, r5, r6g, r6i, r7g, x2g families; source URL in a header comment).
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit**: `feat(health): model and percentage denominators`.

---

### Task 6: Baseline, forecast, checks and score

**Files:**
- Create: `src/health_analytics/{baseline,forecast,checks,scoring}.py`,
  `tests/{test_baseline,test_forecast,test_checks,test_scoring}.py`

**Interfaces:**
- Consumes: `HealthConfig`, `Threshold` (Task 2); `DbReading`, `CheckResult`, `Level` (Task 5).
- Produces:
  - `BaselineResult(state: Literal["normal", "anomaly", "building"], hours: int, mean: float | None,
    std: float | None, latest: float | None)`;
    `baseline(hourly: list[float], cfg: HealthConfig) -> BaselineResult` — history = `len(hourly)`; below
    `min_hours` → `building`; window = `hourly[:-1]` limited to the last `window_days*24`; latest = `hourly[-1]`;
    population stddev; std 0 → `normal`; `abs(latest - mean) > sigma * std` → `anomaly`.
  - `ForecastResult(days_to_90_pct: int | None, days_to_full: int | None, trend_gb_per_day: float | None,
    used_pct: float | None, free_gb: float | None)`;
    `forecast(reading: DbReading, cfg: HealthConfig) -> ForecastResult` — all `None` for clusters and Aurora
    members (`engine` starts with `aurora`) or unknown storage. used bytes = allocated − latest free; `used_pct`
    against `storage_capacity_bytes`. Fit: last `fit_days` of `daily_used_bytes` by least squares; fewer than 2
    daily points but ≥ 24 hourly → hourly fit (slope × 24); fewer than 24 h → days `None` (trend `None`).
    Slope ≤ 0 → days `None`, trend still reported. Days = `floor((target − used_now) / slope_per_day)`, clamped
    at 0. `free_gb` = latest `free_storage_bytes` in GiB.
  - `level_for(value: float | None, t: Threshold) -> Level` — `None` → unknown; above: `≥ critical` critical,
    `≥ warning` warning; below: `≤`. Inclusive at the boundary.
  - `p95(values: list[float]) -> float | None` — `statistics.quantiles(values, n=20, method="inclusive")[18]`,
    single value → itself, empty → `None`.
  - `CHECK_ORDER = ("cpu", "memory", "connections", "latency", "storage", "status", "backups", "maintenance",
    "alarms", "anomaly")` (spec §7.3 table order).
  - `run_checks(reading: DbReading, baselines: dict[str, BaselineResult], fc: ForecastResult, cfg: HealthConfig,
    now: datetime) -> list[CheckResult]` — one per `CHECK_ORDER` name, rules from spec §7.3. `storage` only for
    non-Aurora instances (Aurora → `unknown`). `alarms`: levels from `alarm_level(alarm)` for alarms in `ALARM`.
    `anomaly`: warning when any of `cpu, connections, latency, memory` is `anomaly`; `unknown` when all building.
  - `alarm_level(alarm: dict) -> Literal["warning", "critical"]` — `dbops-*` name ending `-critical` → critical,
    otherwise warning (anomaly and the user's alarms).
  - `cluster_checks(cluster: DbReading, members: dict[str, list[CheckResult]], cfg: HealthConfig, now: datetime) -> list[CheckResult]` —
    per name the worst member result with evidence prefixed `"<member>: "`; `status`, `backups`, `maintenance`
    from the cluster reading, then worst with members'; `storage` → `unknown`.
  - `score(checks: list[CheckResult]) -> int`; `panel_status(score: int, days_to_full: int | None,
    open_alarms: int) -> Literal["OK", "WARNING", "CRITICAL"]` (must equal `frontend/.../fleet_status.db_status`:
    score < 50 or days ≤ 14 → CRITICAL; score 50–79, days 15–30 or alarms > 0 → WARNING);
    `reason(checks, status) -> str | None` — `None` when status OK, else the evidence of the worst check (severity,
    then `CHECK_ORDER`).
  - `rescore_row(row_payload: dict, checks: list[CheckResult]) -> dict` — returns the payload with
    `health_score`, `status`, `reason`, `open_alarms` recomputed (used by the alert worker).
- Evidence wording (copy fixed by spec examples): `"CPU p95 91% (critical ≥ 85%)"`, `"Storage full in 9 days"`,
  `"Freeable memory 8% of 16 GiB (critical ≤ 10%)"`, `"Latency p95 62 ms (critical ≥ 50 ms)"`,
  `"Connections 93% of 112 (critical ≥ 90%)"`, `"Status storage-full"`, `"Backup retention 0 days"`,
  `"Latest restorable time 30 h ago"`, `"Forced maintenance due 2026-12-10"`, `"Alarm dbops-…-critical in ALARM"`,
  `"CPU 3.4σ above its 7-day baseline"`. Numbers: integers for %, no decimals.

- [ ] **Step 1: Write failing tests.**
  - `test_baseline.py`: `test_under_24h_is_building` (23 points → building, hours 23); `test_24h_uses_available`;
    `test_7d_window_caps_at_168`; `test_spike_flags_anomaly` (flat 50 ± 1 noise, latest 80);
    `test_zero_std_never_flags`.
  - `test_forecast.py`: rising (1 GiB/day, 100 GiB cap, 80 used → `days_to_90_pct == 10`, `days_to_full == 20`);
    flat and falling → days `None`; under 24 h → days and trend `None`; 1 daily point + 30 hourly points → hourly
    fit; autoscaling (allocated 100, max 500) → `used_pct` against 500; Aurora → all `None`.
  - `test_checks.py`: parametrised boundaries for cpu (69.9 ok, 70 warning, 85 critical), memory below
    (20 → warning, 10 → critical, 20.1 ok), connections, latency (worse of read/write; Aurora commit latency
    counts); `test_empty_series_gives_unknown` (all `minute` empty → cpu/memory/connections/latency unknown, score
    100); unknown class → memory unknown; status (`storage-full` critical, `modifying` warning, `available` ok);
    backups (retention 0 critical; restorable 25 h ago warning); maintenance (forced in 6 days warning, 8 days ok);
    alarms (critical dbops alarm → critical; user alarm → warning); `test_cluster_takes_worst_member` (evidence
    starts `"prod-orders-db-2: "`).
  - `test_scoring.py`: score (all ok → 100; one warning → 65; critical + unknown → 25); `panel_status` table
    including days 14 → CRITICAL and alarms-only → WARNING; reason picks critical over warning, ties by
    `CHECK_ORDER`; `None` when OK; `rescore_row` after an alarm check flips to critical.
- [ ] **Step 2: Run** `uv run pytest services/health_analytics/tests -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the four modules.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit**: `feat(health): baseline, forecast, checks and score`.

---

### Task 7: Recommendations

**Files:**
- Create: `src/health_analytics/recommend.py`, `tests/test_recommend.py`

**Interfaces:**
- Consumes: Task 5 and Task 6 outputs.
- Produces: `recommendations(reading: DbReading, checks: list[CheckResult], baselines: dict[str, BaselineResult],
  fc: ForecastResult, cfg: HealthConfig) -> list[dict]` — each `{"title", "severity", "evidence": [str, ...],
  "suggested_action"}`, sorted critical → warning → info, then title. `merge_cluster(member_recs: dict[str,
  list[dict]]) -> list[dict]` — one per title, the most severe, evidence prefixed `"<member>: "`.
- Rules (spec §8.2; thresholds from `cfg`, not literals):

  | Title | Fires | Severity |
  |---|---|---|
  | `Increase storage or enable storage autoscaling` | used % ≥ storage warning, or days_to_full ≤ `alert_days_to_full` (instances) | critical at ≥ storage critical or days ≤ `alert_days_to_full`, else warning |
  | `Upgrade instance size` | last 24 hourly CPU means all ≥ cpu critical **and** PI `max_share` ≤ 0.5 (or PI off) | warning |
  | `Investigate high CPU` | CPU p95 ≥ cpu warning, or cpu baseline `anomaly` | critical at ≥ cpu critical, else warning |
  | `Add a connection pooler (RDS Proxy or PgBouncer)` | connections % ≥ connections warning | warning |
  | `Enable automated backups` | backup retention == 0 | critical |

- Evidence lines name value and source, e.g. `"CPU p95 over 1 h: 88% (CloudWatch)"`, `"Top statement: 34% of
  DB load (Performance Insights): SELECT …"`. PI off → the line `"Performance Insights is off; top statements
  unavailable"`. Pooler always adds `"Idle-session count not checked until part 5"`. Every recommendation has at
  least one evidence line (anti-goal).

- [ ] **Step 1: Write failing tests**: one firing and one non-firing test per rule; `Investigate high CPU`
  carries 5 top statements with PI on and the PI-off line with PI off; `Upgrade instance size` suppressed when one
  statement holds 0.6 of load; `test_no_rule_fires_on_missing_data` (empty reading → `[]`);
  `test_every_recommendation_has_evidence` (all rules firing at once); ordering; `merge_cluster` keeps the
  worst per title.
- [ ] **Step 2: Run** `uv run pytest services/health_analytics/tests/test_recommend.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Suggested actions: one plain sentence each (builder's wording).
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit**: `feat(health): recommendation rules`.

---

### Task 8: AWS reader (RDS, CloudWatch, PI)

**Files:**
- Create: `src/health_analytics/aws.py`, `tests/test_aws_reader.py`

**Interfaces:**
- Consumes: `ScopedDb` (dbops_core), `DbReading`, `PiReading`, `denominators` (Task 5), fakes (Task 4).
- Produces:
  - `client_factory(service: str) -> Callable[[str], Any]` (cached per region, adaptive retries).
  - `is_credential_error(exc) -> bool` — same exception set as `executor.aws.is_credential_error` (copy, don't
    import the executor).
  - `class CredentialFailure(Exception)`.
  - `AwsReader(rds: Callable[[str], Any], cloudwatch: Callable[[str], Any], pi: Callable[[str], Any],
    env_tag_key: str)`; `read_region(region: str, dbs: list[ScopedDb], now: datetime) -> dict[tuple[str, str, str],
    DbReading]` keyed `(region, kind, identifier)`, one entry per `ScopedDb` (members included).
    - One paginated `describe_db_instances` / `describe_db_clusters` per region (by-id lookup), one
      `describe_pending_maintenance_actions`, `describe_db_parameters` once per distinct parameter group.
    - `GetMetricData`: three windows per instance (1 h @ 60 s; window_days ×24 h @ 3600 s Average; `fit_days` days
      @ 86400 s Maximum of used bytes — read `FreeStorageSpace` Minimum and derive used); also hourly
      `FreeStorageSpace` Minimum for the last 48 h. Chunks of ≤ 500 queries, follows `NextToken`, query ids
      `q<n>`. Latency seconds × 1000 → ms; `CommitLatency` stays ms. Aurora members: no `FreeStorageSpace`.
    - Alarms: one paginated `describe_alarms` per region (all alarms), kept where namespace `AWS/RDS` and a
      `DBInstanceIdentifier`/`DBClusterIdentifier` dimension names the db; mapped to the contract `Alarm`
      (`threshold` null for anomaly alarms, description `"outside the 3σ anomaly band"`) plus `level`.
    - PI (enabled only): calls and share formula from Task 1; statement text truncated to 500 chars.
    - A `ClientError`/`BotoCoreError` for one database appends to that reading's `errors` and leaves the affected
      fields empty; a credential error anywhere raises `CredentialFailure`.

- [ ] **Step 1: Write failing tests** with `FakeRds`, `FakeCloudWatch`, `FakePI`: fields mapped (storage,
  retention, env tag, `"untagged"` default); latency converted to ms; `max_connections` from the parameter group
  formula; 30 instances → GetMetricData split into ≥ 2 calls of ≤ 500 queries; `test_one_db_error_marks_only_it`
  (fail a PI call → that reading has an error, others clean); `test_credential_error_raises`
  (`fail_next(..., "ExpiredToken")` → `CredentialFailure`); PI off → `pi.enabled is False` and no PI calls; alarm
  filtering (another db's alarm excluded, user's alarm included with level warning).
- [ ] **Step 2: Run** `uv run pytest services/health_analytics/tests/test_aws_reader.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `aws.py`.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit**: `feat(health): AWS reader`.

---

### Task 9: Poller and `health_current` rows

**Files:**
- Create: `src/health_analytics/{poller,rows}.py`, `tests/test_poller.py`, `tests/test_rows.py`

**Interfaces:**
- Consumes: Tasks 3, 5–8; `ScopeResolver` / `ScopeUnavailable` from dbops_core.
- Produces:
  - `evaluate(reading: DbReading, cfg, now) -> Evaluation` and `evaluate_cluster(cluster: DbReading,
    members: dict[str, Evaluation], cfg, now) -> Evaluation`; `Evaluation(checks, baselines, forecast,
    recommendations, payload: dict)` where `payload` is the contract `FleetDatabase` (Task 12 adds the fields):
    `identifier, kind, engine, instance_class` (cluster: writer member's class, else `""`), `env, region,
    health_score, storage {free_gb, trend_gb_per_day, days_to_full, days_to_90_pct, used_pct}, open_alarms,
    status, reason, data_incomplete` (any `errors`), `baseline_hours` (min CPU baseline hours while building, else
    `null`).
  - `cycle_lock(engine, name: str) -> ContextManager[bool]` — Postgres: `pg_try_advisory_lock(hashtext(name))` on a
    dedicated connection, unlocked on exit; sqlite: always `True`.
  - `Poller(engine, scope: ScopeResolver, reader: AwsReader, cfg: HealthConfig, settings, clock, on_polled:
    Callable[[int], None])`; `run_once() -> int | None` (poll id, `None` when another replica held the lock);
    `run_forever(stop: threading.Event)` — ticks every 5 s; polls when no `health_polls` row started within
    `poll_seconds` **or** `refresh_requests.last_at` > latest poll `started_at`; then calls `on_polled(poll_id)`.
  - Cycle: insert `health_polls` (started) → `scope.current()` → per region `read_region` → evaluate members, then
    clusters → **one transaction**: upsert every present row (`missing_since_poll = NULL`), set
    `missing_since_poll = <poll id>` on previously present rows now absent (keep the existing value if set), finish
    the poll row `ok=True, db_count`. `ScopeUnavailable` or `CredentialFailure` → poll row `ok=False` with the error
    (credential text says so), `health_current` untouched.
  - `rows.py`: `fleet_rows(conn) -> list[dict]` (present `fleet_row` payloads); `latest_ok_poll(conn) -> row | None`;
    `resolve(conn, identifier, region=None, kind=None) -> RowKey` (case-insensitive; a member resolves to its
    parent cluster row; raises `ApiProblem(404, "not_found")` or `ApiProblem(409, "ambiguous", …)` naming the
    matches and saying to pass `region`/`kind`); `get_row(conn, key) -> dict`; `upsert_row(conn, key, **cols)`.

- [ ] **Step 1: Write failing tests.**
  - `test_poller.py` (sqlite engine, FakeRds + FakeCloudWatch with an hour of CPU at 91 for one instance):
    `test_poll_writes_rows_and_poll` (instance row critical, reason `"CPU p95 91% (critical ≥ 85%)"`,
    `health_polls.ok`); `test_cluster_row_and_members` (one fleet row for the cluster, member rows
    `fleet_row=False`, cluster evidence names the member); `test_untag_sets_missing_marker` (second poll after
    untag → `missing_since_poll` = that poll id, row not in `fleet_rows`; third poll keeps the first id);
    `test_retag_clears_marker`; `test_scope_failure_leaves_rows` (`ok=False`, rows unchanged);
    `test_credential_failure_logged_as_such`; `test_data_incomplete_flag`; `test_refresh_triggers_poll`
    (`refresh_requests.last_at` after the last poll → `run_forever` polls on its next tick; drive with a fake clock
    and a stop event).
  - `test_rows.py`: resolve by exact, upper-case, member→cluster; same identifier as instance in two regions →
    409 `ambiguous`; with `region=` → resolved; missing → 404.
- [ ] **Step 2: Run** `uv run pytest services/health_analytics/tests/test_poller.py services/health_analytics/tests/test_rows.py -q`.
  Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit**: `feat(health): poller and health_current rows`.

---

### Task 10: Alarm reconciler

**Files:**
- Create: `src/health_analytics/alarms.py`, `tests/test_alarms.py`
- Modify: `src/health_analytics/poller.py` (write `inputs` per row)

**Interfaces:**
- Consumes: `health_current.inputs` written by the poller: `{instance_class, engine, kind, class_memory_bytes,
  max_connections, allocated_bytes, capacity_bytes, aurora_member: bool}` (null fields when unknown); Task 1's
  anomaly-alarm result; `write_audit` from dbops_core.
- Produces:
  - `alarm_name(region, kind, identifier, metric, level) -> str` (≤ 255; hashed identifier when longer).
  - `desired_alarms(key: tuple[str, str, str], inputs: dict, cfg: HealthConfig) -> dict[str, dict]` — name →
    `PutMetricAlarm` kwargs, for instances and Aurora members only (clusters get none). Per level (warning,
    critical), `Namespace="AWS/RDS"`, dimension `DBInstanceIdentifier`, `Period`/`EvaluationPeriods`/
    `DatapointsToAlarm` from cfg, `TreatMissingData="notBreaching"`, no `AlarmActions`/`OKActions`, tags as in
    Global Constraints:
    - cpu: `CPUUtilization` Average `>=` pct.
    - memory: `FreeableMemory` Minimum `<=` pct/100 × `class_memory_bytes` (skip when unknown).
    - connections: `DatabaseConnections` Maximum `>=` pct/100 × `max_connections` (skip when unknown).
    - read-latency / write-latency: `ReadLatency`/`WriteLatency` Average `>=` ms/1000.
    - commit-latency (Aurora members only): `CommitLatency` Average `>=` ms.
    - storage (non-Aurora instances): `FreeStorageSpace` Minimum `<=` `allocated_bytes − pct/100 × capacity_bytes`;
      skip that level when the value is ≤ 0 (autoscaling headroom: it cannot breach before AWS grows the volume).
    - One `cpu`/`anomaly` alarm: metrics `m1` + `ad1 = ANOMALY_DETECTION_BAND(m1, <anomaly_band>)`,
      `ThresholdMetricId="ad1"`, `GreaterThanUpperThreshold`.
  - `Reconciler(engine, cloudwatch: Callable[[str], Any], cfg, regions, clock)`;
    `run_once(poll_id: int | None = None, allow_empty: bool = False) -> ReconcileResult(created, updated, deleted,
    skipped: list[str])`; `run_forever(stop, wake: threading.Event)`; takes `cycle_lock(engine,
    "dbops-health-reconcile")`.
  - `main(argv=None)` for `dbops-health-reconcile [--allow-empty]`: builds from env like `main.py`, runs once,
    prints the result.
- Algorithm (per region):
  1. Latest `health_polls` row not `ok` → do nothing (spec "scope read failed").
  2. Desired = union of `desired_alarms` over present rows with non-null inputs. A row with `data_incomplete` or
     null inputs contributes **its existing alarms as "keep"** (no create/update/delete for it).
  3. Existing = `describe_alarms(AlarmNamePrefix="dbops-")`.
  4. Create missing; update where any desired kwarg differs from the described alarm (compare the fields set,
     thresholds with `math.isclose`); after `put_metric_alarm` call `tag_resource`.
  5. Delete candidates = existing names not desired. For each, `list_tags_for_resource`: no
     `dbops:managed-by=health-analytics` → never touch. Database from `dbops:database`: delete when it's present
     (stale metric/level) or when its row has `missing_since_poll < poll_id` (absent in two successful polls) or
     no row at all; otherwise wait. Delete in batches of ≤ 100; then delete rows whose alarms are all gone and
     `missing_since_poll` is set.
  6. Empty guard: present rows == 0 and any managed `dbops-*` alarm exists and not `allow_empty` → delete nothing,
     `log.error`, write audit `alarms.delete_skipped` (user `health-analytics`, `result="ok"`, detail with the
     count) **once per incident** (in-memory flag reset by the next non-empty run).

- [ ] **Step 1: Write failing tests** (`FakeCloudWatch`, rows inserted directly):
  `test_creates_on_new_database` (expected names and thresholds: connections warning = 0.75 × 112 = 84,
  read-latency critical = 0.05 s, storage warning on 100 GiB no autoscaling = 20 GiB in bytes);
  `test_deletes_after_two_polls` (absent marker = poll 5: at poll 5 nothing deleted, at poll 6 deleted);
  `test_updates_after_resize` (class memory doubles → memory alarms updated, others untouched);
  `test_updates_after_storage_change`; `test_never_touches_non_dbops_alarms` (assert no call names them);
  `test_untagged_dbops_alarm_is_left_alone`; `test_scope_failure_does_nothing` (latest poll `ok=False` → zero
  write calls); `test_empty_set_guard` (no writes, one audit row over two runs); `test_allow_empty_deletes`;
  `test_name_over_255_is_hashed` and `test_hashed_name_round_trip` (deletion of a hashed-name alarm works via its
  tags); `test_incomplete_db_keeps_its_alarms`; `test_unknown_memory_skips_memory_alarms`;
  `test_autoscaling_storage_level_skipped_when_unreachable`; `test_aurora_member_gets_commit_latency_no_storage`.
- [ ] **Step 2: Run** `uv run pytest services/health_analytics/tests/test_alarms.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement**, and make the poller write `inputs`.
- [ ] **Step 4: Run** the health tests. Expected: PASS.
- [ ] **Step 5: Commit**: `feat(health): alarm reconciler`.

---

### Task 11: Alert worker

**Files:**
- Create: `src/health_analytics/alerts.py`, `tests/test_alerts.py`

**Interfaces:**
- Consumes: `rows.py` (Task 9), `scoring.rescore_row`, `checks.alarm_level` (Task 6), `write_audit`; event fields
  per Task 1's recorded payload.
- Produces:
  - `AlarmEvent(region, alarm_name, state, previous_state, at: datetime, reason: str, metric: str, level: str)`;
    `parse_event(body: str) -> AlarmEvent | None` — `None` for valid JSON whose state isn't `ALARM`/`OK`; raises
    `ValueError` for malformed bodies. `metric`/`level` from the alarm's row in `health_current.alarms` when found,
    else parsed from the name's last two segments.
  - `AlertWorker(engine, sqs: Callable[[str], Any], sns: Any, queue_urls: dict[str, str], topic_arn: str,
    cooldown_minutes: int, clock)`; `handle(region: str, message: dict) -> bool` (True = delete);
    `flush_pending() -> int` (messages published); `run_loop(region, stop)` (one long-poll loop per queue,
    `WaitTimeSeconds=20`, `MaxNumberOfMessages=10`, calls `flush_pending()` after each receive);
    `loops: dict[str, threading.Thread]` for `/healthz`.
- `handle`, in **one transaction**:
  1. Insert into `alerts` with `ON CONFLICT (sqs_message_id) DO NOTHING` (sqlite: `INSERT OR IGNORE`); already
     present → return True (delete, nothing else).
  2. Find the row whose `alarms` list holds `alarm_name` (in `region`); if found, set that alarm's `state`/`since`,
     recompute its `alarms` check and `rescore_row`; if it's an Aurora member, recompute the parent cluster's
     `alarms` check as worst-of-members and rescore it. Not found → skip (Review Focus 5).
  3. `write_audit(user="health-analytics", action="alert.fired" | "alert.resolved", tool=metric,
     database=<alarm's database>, detail=reason)`.
  4. Cooldown: if no `alerts` row for (database, metric, level) has `published_at > now − cooldown` → publish
     this one (Subject `[CRITICAL] prod-orders-db CPU 91%` / `[RESOLVED] …`, body: reason, state change, time,
     `"Open DB Ops → fleet panel → <identifier>"`), set `published=True, published_at=now`, and mark older
     unpublished rows for the key `published=True`. Else leave `published=False`.
  5. SNS error → raise (transaction rolls back) → return False; the message stays for redelivery.
- `flush_pending`: keys with `published=False` rows whose last `published_at` is older than the cooldown; claim the
  latest unpublished row `FOR UPDATE SKIP LOCKED` (sqlite: plain select); if its state ≠ the last published state
  → publish once (`[STILL FIRING]` for ALARM, `[RESOLVED]` for OK) and set `published_at`; either way mark all
  unpublished rows for the key `published=True`.
- `run_loop`: `ValueError` from `parse_event` → log, don't delete; `handle` returns True → `delete_message` after
  commit.

- [ ] **Step 1: Write failing tests** (sqlite, FakeSQS, FakeSNS, a row with a `dbops-*` cpu-critical alarm):
  `test_alarm_turns_row_red_immediately` (payload status `CRITICAL`, reason names the alarm, `open_alarms == 1`);
  `test_member_alarm_updates_cluster_row`; `test_audit_rows_written` (fired then resolved);
  `test_redelivery_is_idempotent` (same message id twice → one alert row, one SNS publish, one audit row);
  `test_cooldown_suppresses_and_flush_sends_latest` (ALARM at t0 published; OK at t0+2 min suppressed; ALARM at
  t0+4 min suppressed; flush at t0+11 min → nothing sent because latest == last sent; variant ending OK → one
  `[RESOLVED]`); `test_cooldown_is_per_metric_and_level` (cpu-critical and cpu-warning both publish);
  `test_sns_failure_keeps_message` (`fail_next` → message not deleted, no alert row; redelivery after
  `make_visible()` succeeds); `test_malformed_body_not_deleted`; `test_insufficient_data_deleted_unrecorded`;
  `test_unknown_database_still_published`.
- [ ] **Step 2: Run** `uv run pytest services/health_analytics/tests/test_alerts.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit**: `feat(health): alert worker with SNS cooldown`.

---

### Task 12: Contract, API, reports and the mock

The contract change is breaking (nullable fields), so the contract, the service routes and the mock land together.

**Files:**
- Modify: `contracts/health-analytics.yaml`, `mock_backend/src/mock_backend/{seed,routes_health}.py`,
  `mock_backend/tests/test_health_routes.py`, `tests/test_contracts.py` (if it enumerates paths)
- Create: `src/health_analytics/{routes,app,main,reports}.py`, `tests/test_routes.py`, `tests/test_app.py`,
  `tests/test_reports.py`

**Interfaces:**
- Contract changes (spec §9): `FleetDatabase` += required `status` (enum), `reason` (`[string, "null"]`),
  `data_incomplete` (bool); optional `baseline_hours` (`[integer, "null"]`, plan decision: the panel's
  "baseline building" text needs it). `Storage` += required `days_to_90_pct`, `used_pct` (nullable); `free_gb`,
  `trend_gb_per_day` nullable. `Alarm.threshold` nullable. New `Recommendation` schema and
  `GET /fleet/{identifier}/recommendations`. Optional `region` and `kind` query params and `409 ambiguous` on both
  per-database paths. `503 stale` on `/fleet` and `/fleet/summary`. Version `0.2.0`.
- Routes (`routes.py`), all reading Postgres:
  - `/fleet` (`env`, `engine` filters) and `/fleet/summary` (same counting as the mock); both raise
    `ApiProblem(503, "stale", "Health data is older than <n> minutes (as of <iso>)")` when the latest ok poll is
    older than `3 × poll_seconds`, or `"no successful poll yet"` when there is none. `as_of` = that poll's `ended_at`.
  - `/fleet/{identifier}/alarms` and `/recommendations` via `rows.resolve` (recommendations most severe first).
  - `POST /refresh`: transaction on `refresh_requests` id 1 (`SELECT … FOR UPDATE` on Postgres): within 60 s →
    `429 rate_limited`; else set `last_at`, `app.state.poll_wake.set()`, return `{}` (202).
  - `POST /reports/fleet-health` (`env` body): `create_report(kind="fleet_health", created_by=caller)`, build on a
    daemon thread with `reports.build_fleet_report(conn, env) -> dict[str, str]` (md + csv: one row per fleet
    database with status, score, reason, storage, alarms, and each recommendation's title/severity), then
    `finish_report` / `fail_report`. Startup marks leftover `generating` fleet reports failed (`fail_generating`).
- `create_app(settings, engine, cfg, *, poller=None, reconciler=None, alert_worker=None, clock=None) -> FastAPI` —
  lifespan starts the poller thread, reconciler thread (woken by the poller's `on_polled`) and one alert loop per
  queue when the components are given; `/healthz` 503 unless the DB answers and every expected thread
  (poller, reconciler, each alert loop) is alive, body `{"ok", "db", "threads": {...}}`.
- `main.build_from_env()` — `check_profiles`, `load_settings`, `check_settings`, `load_config`, clients, `ScopeResolver(ttl_s=0)`.
- Mock: seed rows gain `status` (computed with the same rule), `reason` (`null` when OK, else a seed string),
  `data_incomplete: false`, storage `days_to_90_pct`/`used_pct`; one Aurora-like seed row with null `free_gb`,
  `trend_gb_per_day`, `used_pct`; one anomaly alarm with `threshold: null`; seeded recommendations for two
  databases and the new route.

- [ ] **Step 1: Write failing tests.**
  - `test_routes.py` (rows and a poll inserted directly, `ContractChecker` over `health-analytics.yaml` like the
    executor's): every endpoint's 200 body validates; `test_fleet_before_first_poll_is_stale`;
    `test_stale_after_three_intervals` (poll ended 16 min ago with 300 s → 503, 14 min → 200);
    `test_recommendations_most_severe_first`; `test_member_identifier_resolves_to_cluster`;
    `test_ambiguous_identifier_409` and `test_region_param_disambiguates`; 404 for unmanaged; `test_refresh_rate_limited`
    (second call within 60 s → 429; at +61 s → 202 and `poll_wake` set); `test_fleet_report_written_to_postgres`
    (report `ready`, md contains a recommendation title, `created_by` = caller); 401 without headers.
  - `test_app.py`: `/healthz` 503 when a thread is dead, 200 when all alive (inject dummy components with a
    `run_forever`/`run_loop` that block on the stop event).
  - Mock: `test_health_routes.py` validates `/fleet` and `/recommendations` against the extended contract;
    `test_route_coverage` passes unchanged.
- [ ] **Step 2: Run** `uv run pytest services/health_analytics mock_backend -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the contract, routes, app, main, reports, and mock changes.
- [ ] **Step 4: Run** `uv run pytest -q`. Expected: PASS except frontend tests that relied on the old non-null
  storage shape, if any — fix them in Task 14, but list them here; if none fail, note that.
- [ ] **Step 5: Commit**: `feat(health): API, contract 0.2.0, fleet reports, mock conformance`.

---

### Task 13: agent-api: drop the fleet bridge, add `get_database_health`

**Files:**
- Create: `services/agent_api/src/agent_api/{routes_reports,health_client}.py`,
  `services/agent_api/tests/test_health_tool.py`, `services/agent_api/tests/test_routes_reports.py`
- Modify: `agent_api/{app,settings,tools,prompt,runner}.py`, `services/agent_api/tests/conftest.py`
- Delete: `agent_api/fleet_bridge.py`, `tests/test_fleet_bridge.py`

**Interfaces:**
- Consumes: `/fleet` and `/fleet/{id}/recommendations` (Task 12).
- Produces:
  - `routes_reports.router: APIRouter` — `/reports`, `/reports/{id}`, `/reports/{id}/download` from Postgres only
    (fleet_health reports are now ordinary rows).
  - `Settings.health_url` (`HEALTH_URL`, default `http://health-analytics:8000`); `mock_backend_url` removed;
    `create_app(..., health_transport: httpx.BaseTransport | None = None)` replaces `mock_transport`.
  - `HealthClient(base_url, service_token, transport=None)`; `database_health(username: str, db: ScopedDb) -> dict`
    → `{"database": <fleet row>, "recommendations": [...]}`. Finds the fleet row by `(region, kind, identifier)`,
    using `db.cluster` and kind `cluster` for an Aurora member; recommendations with `region` and `kind` params.
    `HealthUnavailable(message)` on connection errors, 5xx (message carries the `stale` text), or a missing row.
  - `build_tools(..., health: HealthClient)` adds `get_database_health(identifier: str)` for **every** role:
    resolves through `scope.current().get(identifier)` (None → `_error("<id> is not in scope")`), else returns
    `database_health(caller.username, db)`; `HealthUnavailable` → `_error(message)`.
  - Prompt: one line — use `get_database_health` for "why is X red / what should I do about X"; never propose a
    change from its output unless the user asks.

- [ ] **Step 1: Write failing tests**: `test_health_tool.py` — tool offered to READ; out-of-scope refused without
  an HTTP call; member instance asks for the cluster row; caller's username sent as `X-DBOps-User`;
  `503 stale` → error text contains "older than"; unreachable → "health-analytics unavailable".
  `test_routes_reports.py` — list/get/download a `fleet_health` report row from Postgres; no outbound HTTP.
  Prompt test asserts the new line. `test_wiring.py` updated for the new settings.
- [ ] **Step 2: Run** `uv run pytest services/agent_api -q`. Expected: FAIL.
- [ ] **Step 3: Implement**; delete the bridge and its test.
- [ ] **Step 4: Run** `uv run pytest -q && uv run ruff check .`. Expected: PASS.
- [ ] **Step 5: Commit**: `feat(agent-api): get_database_health tool; reports served from Postgres only`.

---

### Task 14: Frontend

**Files:**
- Modify: `frontend/src/dbops_frontend/{fleet_status,api/health,format}.py`,
  `views/{fleet_panel,audit_reports}.py`; tests `test_fleet_status.py`, `test_fleet_panel.py`,
  `test_audit_reports_view.py`, `test_api_clients.py`

**Interfaces:**
- Consumes: contract 0.2.0 (Task 12), via the mock in tests.
- Produces:
  - `HealthApi.recommendations(identifier: str) -> list[dict]`.
  - `status_reason(db)` returns `db["reason"]` when the key is present and non-null, else the current client-side
    reason (mock fallback). `db_status(db)` uses `db["status"]` when present, else the current rule.
  - Null `free_gb`/`trend_gb_per_day`/`used_pct` render as "no storage signal" wherever storage is formatted.
  - Row expansion: alarms (threshold `null` → `"anomaly band"`), then **Recommendations**: one bordered card each
    with `status_badge_html`-style severity badge, bold title, evidence as a bullet list, suggested action as a
    caption; "No recommendations." when empty; `"baseline building (n h of 24)"` when `baseline_hours` is not
    null; `"some checks couldn't read AWS"` when `data_incomplete`.
  - Audit & reports: a **Show alerts** button that sets the user filter to `health-analytics` and reruns.

- [ ] **Step 1: Write failing tests**: `test_api_reason_preferred` and `test_client_reason_fallback`;
  `test_null_storage_is_no_signal` (no crash, no storage cause); panel expansion shows a recommendation card's
  title, evidence and action (AppTest against a stubbed `HealthApi`); baseline-building and data-incomplete
  captions; anomaly alarm renders without a numeric threshold; `test_show_alerts_sets_filter`.
- [ ] **Step 2: Run** `uv run pytest frontend -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** All user-supplied text through `md_inline` / `html.escape` as today.
- [ ] **Step 4: Run** `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit**: `feat(frontend): API reasons, recommendation cards, alerts shortcut`.

---

### Task 15: IAM policy, CloudFormation template, packaging, compose, docs, smoke

**Files:**
- Create: `services/health_analytics/iam-policy.json`, `services/health_analytics/tests/test_iam_policy.py`,
  `infra/health-alerts.yaml`, `services/health_analytics/tests/test_template.py`,
  `services/health_analytics/Dockerfile`, `services/health_analytics/requirements.lock`, `scripts/smoke_health.py`
- Modify: `docker-compose.yml`, `.env.example`, `README.md`

**Interfaces and values:**
- **`iam-policy.json`**: spec §13's statements with Sids; anomaly-detector actions only if Task 1 said so.
  `test_iam_policy.py` asserts: no `*` action; every write action (`Put*`, `Delete*`, `Tag*`, `sqs:DeleteMessage`,
  `sqs:ChangeMessageVisibility`, `sns:Publish`) has resources only under `arn:aws:cloudwatch:*:*:alarm:dbops-*`,
  `arn:aws:sqs:*:*:dbops-health-alerts*`, or the topic ARN placeholder; `rds:` actions ⊆ {`rds:Describe*`,
  `rds:ListTagsForResource`}; the action set equals the calls the code makes (a fixed list in the test).
- **`infra/health-alerts.yaml`** (long-form intrinsics only — `{"Ref": …}`, `Fn::GetAtt`, `Fn::If` — so
  `yaml.safe_load` parses it): parameter `CreateTopic` (`"true"|"false"`, default `"false"`), `TopicName`
  (default `dbops-health-alerts`); SQS `dbops-health-alerts` with redrive to `dbops-health-alerts-dlq`
  (`maxReceiveCount` 5, DLQ retention 14 days); queue policy allowing `events.amazonaws.com` `sqs:SendMessage`
  conditioned on the rule ARN; EventBridge rule: `source: [aws.cloudwatch]`, `detail-type: [CloudWatch Alarm
  State Change]`, `detail.alarmName: [{prefix: dbops-}]`, `detail.state.value: [ALARM, OK]`, target the queue with
  `DeadLetterConfig` → DLQ; conditional SNS topic. Outputs `QueueUrl`, `TopicArn` (conditional).
  `test_template.py` asserts the pattern, prefix, states, redrive, and that the topic is conditional.
- **Dockerfile**: executor's, with `health_analytics` paths and `uvicorn health_analytics.main:build_from_env`.
  Lock: `uv export --frozen --package health-analytics --no-dev --no-hashes --no-emit-workspace -o
  services/health_analytics/requirements.lock`.
- **`docker-compose.yml`**: remove `mock-backend` and every reference (agent-api `MOCK_BACKEND_URL` and
  `depends_on`, frontend `depends_on`); agent-api gets `HEALTH_URL: http://health-analytics:8000`; new
  `health-analytics` service: env from spec §6 (`HEALTH_ALERTS_QUEUE_URLS` and `HEALTH_ALERTS_TOPIC_ARN` required
  `:?`), `AWS_PROFILE: ${HEALTH_AWS_PROFILE:?…}`, `HEALTH_AWS_PROFILE`, `AGENT_API_AWS_PROFILE: ${AWS_PROFILE}`,
  `EXECUTOR_AWS_PROFILE`; volumes `./config/users.yaml`, `./config/health.yaml:/config/health.yaml:ro`,
  `~/.aws:/root/.aws:ro`, `~/.aws/login:/root/.aws/login`; healthcheck; depends on `migrate`. Frontend
  `HEALTH_URL: http://health-analytics:8000` and depends on it healthy. Update the header comment.
- **`.env.example`**: a part-4 block with `HEALTH_AWS_PROFILE`, `HEALTH_ALERTS_QUEUE_URLS`,
  `HEALTH_ALERTS_TOPIC_ARN`, `HEALTH_POLL_SECONDS`, `DBOPS_ENV_TAG_KEY`; `MOCK_TIME_SCALE` marked test-only.
- **`README.md`**: "Part 4: health-analytics" — deploying the template once per region (`CreateTopic=true` in one
  home region), subscribing to the topic (email/SMS/AWS Chatbot), the third principal and its policy, the
  `dbops-health-reconcile --allow-empty` command, the smoke command, and that the mock is now a test double only.
- **`smoke_health.py`**: `--health-url --user --region --identifier [--force-alarm]`. Waits (≤ 15 min) for
  `dbops-*` alarms on the identifier; with `--force-alarm`, refuses any alarm name not starting `dbops-`, lowers
  the cpu-warning alarm's threshold to 0, waits for the panel row to show it (`/fleet/{id}/alarms` state ALARM and
  row status ≠ OK) and asks the operator to confirm the SNS message arrived, then restores the original
  `PutMetricAlarm` kwargs in a `finally`. Exits non-zero on timeout.

- [ ] **Step 1: Write failing tests** `test_iam_policy.py`, `test_template.py`, and
  `tests/test_compose.py::test_mock_backend_not_in_compose` (load `docker-compose.yml`; no `mock-backend` service
  or URL anywhere; frontend and agent-api `HEALTH_URL` point at `health-analytics`).
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement everything above.**
- [ ] **Step 4: Verify.** `uv run pytest -q && uv run ruff check .` → PASS. With Docker:
  `AWS_PROFILE=default EXECUTOR_AWS_PROFILE=x HEALTH_AWS_PROFILE=y HEALTH_ALERTS_QUEUE_URLS=us-east-1=https://q
  HEALTH_ALERTS_TOPIC_ARN=arn:aws:sns:us-east-1:0:t DBOPS_SERVICE_TOKEN=x docker compose build && docker compose config`
  → images build; config has `health-analytics` and no `mock-backend`.
- [ ] **Step 5: Commit by explicit path**: `feat(health): IAM policy, alerts template, compose wiring, docs, smoke`.

---

## Final verification (after the whole-branch review)

1. `uv run pytest -q` and `uv run ruff check .` green; Postgres variants (`DBOPS_TEST_PG_URL`) green, including a
   Postgres run of `test_alerts.py` and `test_routes.py::test_refresh_rate_limited` (row locks and `ON CONFLICT`).
2. `docker compose up --build`: the panel shows "unavailable" until the first poll, then real rows.
3. **Real AWS** (with the user's go-ahead; creates IAM/CFN resources): deploy `infra/health-alerts.yaml` in
   `us-east-1` with `CreateTopic=true`, subscribe an email, recreate the spike databases, run
   `scripts/smoke_health.py --force-alarm`, then tear down (`spike_health.py down`, delete the stack).
