# DB Ops part 4: health-analytics: design

Status: draft for approval · 2026-12-05

This builds on three earlier specs:
- [Part 1](2026-11-14-db-ops-frontend-design.md): architecture and contracts. §7.3 covers health-analytics.
- [The fleet panel](2026-11-16-fleet-panel-design.md).
- [Part 3](2026-12-03-executor-design.md): the shared `dbops_core` package, Postgres data, and the worker-thread patterns.

Where this document says nothing, those specs still hold.

## 1. Intent

The fleet panel on every page shows **real health** for the databases DB Ops manages, which are the same set chat and the executor work on. Health-analytics:
- watches those databases through AWS;
- keeps CloudWatch alarms on them;
- forecasts storage;
- spots anomalies against each database's own baseline;
- turns the evidence into recommendations;
- alerts people through SNS when an alarm fires.

After this part, the mock backend no longer runs in compose. It stays only as a test double for the frontend's tests.

## 2. Decisions taken in conversation

| Topic | Decision | By |
|---|---|---|
| Alarm settings | 1-minute period. An alarm fires when 3 of the last 5 points breach. One alarm per database, metric and level. Both ALARM and OK transitions go to EventBridge | user |
| Baseline anomaly | A metric is an anomaly when its latest hour deviates more than 3σ from its trailing 7-day mean. It needs at least 24 h of history; below 7 days the window shrinks to the history available. For CPU there is also a CloudWatch anomaly-detection alarm with a band of 3 | user |
| Storage forecast | A linear fit over the last 14 daily points (minimum 24 h), reported as days to 90% and days to full | user |
| Thresholds and settings | The user's `health:` configuration (§6), loaded from a file | user |
| Recommendation rules | The user's nine rules. Each returns `{title, severity, evidence[], suggested_action}` | user |
| In-database signals | **Option C.** Part 4 uses AWS APIs only: CloudWatch, Performance Insights and RDS, with no database login. Rules that need SQL inside the database move to part 5 | user |
| Who creates alarms | **Option A.** health-analytics reconciles its own `dbops-*` alarms using a narrow write permission. A one-time CloudFormation template sets up the EventBridge rule, an SQS queue and the SNS topic | user |
| Alert destination | **Option B.** Alerts appear in DB Ops (panel and history) and are published once to an SNS topic, with a 10-minute cooldown. Subscriptions are managed in AWS | user |
| Build shape | **Option A.** One container, like the executor: FastAPI plus three background threads (poller, alarm reconciler, alert worker) | user |
| Where recommendations show | In the fleet panel's row expansion, and through a read-only chat tool. Not on Approvals | my proposal, not objected to |
| Poll interval, `env`, score | Poll every 5 minutes. `env` comes from a tag. The score is the minimum over the per-check sub-scores (§7.4) | my proposal, not objected to |

## 3. Goals, non-goals, anti-goals

**Goals**
- The panel shows every managed database with its real status and the main reason for it. Clicking a database shows its alarms and recommendations.
- A database whose alarm fires turns red in the panel within seconds, not at the next poll, and the people subscribed to the SNS topic hear about it.
- Every alarm DB Ops creates follows the user's settings and tracks the managed set. A newly tagged database gets alarms within one poll, and a database that loses the tag has its alarms removed.
- Recommendations always show the evidence they rest on.

**Non-goals (this part)**
- In-database checks, deferred to part 5:
  - seq scans on large tables;
  - open-transaction age;
  - blocked sessions;
  - share of old rows;
  - idle-session counts.
  
  Four of the nine rules depend on them (§8.3).
- Turning recommendations into change requests automatically. A user still asks chat to propose a change, and new change types belong to later parts.
- Real login (still the interim header identity from part 1).

**Anti-goals: these count as failures even if everything else works**
- An alarm, or any other AWS write, on a database outside the managed set, or touching any alarm not named `dbops-*`.
- Alarms left behind for a database that left the managed set.
- The panel showing stale data as if it were current (part 1 §8.7: show nothing rather than stale data).
- Alert storms: a flapping metric sending a stream of SNS messages.
- A recommendation without the evidence that triggered it.

## 4. Approaches

### 4.1 In-database signals (decided: C)

| | Approach | Outcome |
|---|---|---|
| A | AWS APIs only, and the in-database rules dropped | Rejected: it loses half the rules for good |
| B | A read-only login on each database through Secrets Manager. Needs network access into each VPC and separate Postgres and MySQL queries | Deferred to part 5 |
| **C** | **A now, B as part 5** | **Chosen** |

### 4.2 Alarms and EventBridge (decided: A)

| | Approach | Outcome |
|---|---|---|
| **A** | **health-analytics reconciles its `dbops-*` alarms. The rule, queue and topic come from a one-time template** | **Chosen**: alarms stay current within one poll; the write permission is narrow and never touches a database |
| B | Alarms come from the template, redeployed whenever the managed set changes | Rejected: alarms are only as current as the last deploy |
| C | No CloudWatch alarms; health-analytics evaluates the rules itself | Rejected: alerts would exist only inside DB Ops and stop whenever the service is down |

### 4.3 Alert destination (decided: B)

| | Approach | Outcome |
|---|---|---|
| A | Inside DB Ops only | Rejected: it doesn't reach anyone who isn't looking |
| **B** | **DB Ops plus an SNS topic** (email or SMS, and Slack through AWS Chatbot) | **Chosen** |
| C | DB Ops plus a direct Slack webhook | Rejected: it ties the product to Slack and adds a secret |

### 4.4 Build shape (decided: A)

| | Approach | Outcome |
|---|---|---|
| **A** | **One container, the executor's pattern: FastAPI plus poller, reconciler and alert-worker threads** | **Chosen**: reuses the stack, and CloudWatch keeps alarms firing if the process is down |
| B | A separate alert-worker container | Rejected: one more image, service and credential set, for little gain |
| C | Lambda for the poller and the consumer | Rejected: part of the product would live outside compose and need its own deploy pipeline |

## 5. Architecture after part 4

```
browser ─▶ frontend ──AGENT_API_URL──▶ agent-api ─────────┐
                   ├──EXECUTOR_URL───▶ executor ──────────┼──▶ postgres
                   └──HEALTH_URL─────▶ health-analytics ──┘
                                           │  ▲
           RDS / CloudWatch / PI reads ◀───┘  │ SQS (alarm state changes)
           dbops-* alarms (reconciled)        │
                                CloudWatch ──▶ EventBridge rule ──▶ SQS queue
                                health-analytics ──▶ SNS topic ──▶ email / SMS / Slack (AWS Chatbot)
```

- **`health-analytics`** (new) is a workspace package at `services/health_analytics`. It depends on `dbops_core` for:
  - identity;
  - the scope resolver;
  - the schema and migrations;
  - the audit and report repositories.

  The FastAPI app serves `contracts/health-analytics.yaml` (§9). Its lifespan starts three threads (§7):
  - **poller**: every 5 minutes, and on `/refresh`;
  - **alarm reconciler**: runs after each poll;
  - **alert worker**: long-polls SQS.

  The poller and reconciler take a Postgres advisory lock for each cycle, so only one replica does the work. The alert worker is safe in several replicas, because SQS hands each message to one reader.
- **`migrate`** gains the new tables (§10).
- **`agent-api`** changes:
  - The fleet-report bridge to the mock is removed, because fleet-health reports now live in Postgres (§9.4).
  - A new read-only chat tool, `get_database_health(identifier)`, calls health-analytics (§11).
- **`frontend`** changes:
  - `HEALTH_URL` points at health-analytics.
  - The panel shows the API's `reason`, plus recommendation cards in the row expansion (§12).
- **`mock-backend`** leaves compose. Nothing in the running stack calls it any more. It stays in the repo as the frontend's test double and keeps conforming to all three contracts.
- **The CloudFormation template** `infra/health-alerts.yaml` (new) creates:
  - the EventBridge rule, with a dead-letter queue (DLQ) for messages that keep failing;
  - the SQS queue and its policy;
  - the SNS topic.

  CloudWatch alarm events only reach EventBridge in the alarm's own region, so an admin deploys it **once per managed region**. The `CreateTopic` parameter is set to true in one home region only; SNS accepts publishes from any region (my call).
  - The stacks' outputs are a queue URL per region and the topic ARN, which go into health-analytics' environment.
  - The alert worker runs one long-poll loop per queue, and `/healthz` counts every loop.
  - At startup, every region in `DBOPS_AWS_REGIONS` must have a queue, or the service refuses to start.

## 6. Configuration

A YAML file at `DBOPS_HEALTH_CONFIG` (default `/config/health.yaml`), shipped as `config/health.yaml` with the user's values:

```yaml
health:
  thresholds:
    cpu_pct:               {warning: 70, critical: 85, anomaly_band: 3}
    storage_used_pct:      {warning: 80, critical: 90}
    connections_pct:       {warning: 75, critical: 90}
    freeable_mem_pct:      {warning: 20, critical: 10, direction: below}
    latency_ms:            {warning: 20, critical: 50}
    longest_txn_seconds:   {warning: 300, critical: 900}   # part 5 (needs a database login)
    blocked_sessions:      {warning: 5, critical: 20}      # part 5
  baseline: {window_days: 7, min_hours: 24, sigma: 3}
  storage_forecast: {fit_days: 14, alert_days_to_full: 14}
alarms:
  period_seconds: 60
  datapoints_to_alarm: 3
  evaluation_periods: 5
alert_worker:
  cooldown_minutes: 10
```

The file is validated at startup against a fixed schema. Unknown keys, missing levels, or warning/critical values in the wrong order for their direction stop the service with a clear error (my call). The two part-5 thresholds are accepted and ignored until part 5.

**Environment variables (new)**

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | the shared Postgres |
| `DBOPS_SERVICE_TOKEN`, `DBOPS_USERS_FILE` | identity |
| `DBOPS_SCOPE_TAG_KEY`, `DBOPS_SCOPE_TAG_VALUE`, `DBOPS_AWS_REGIONS` | the same values as the other services |
| `DBOPS_ENV_TAG_KEY` | the tag `env` is read from, default `env` |
| `HEALTH_POLL_SECONDS` | poll interval, default 300 |
| `HEALTH_ALERTS_QUEUE_URLS` | the template's queue output for each region, as `region=url` pairs separated by commas, one entry per region in `DBOPS_AWS_REGIONS` |
| `HEALTH_ALERTS_TOPIC_ARN` | the SNS topic, from the template's home-region stack |
| `HEALTH_AWS_PROFILE` | in compose, mapped to the container's `AWS_PROFILE` |

health-analytics uses **its own AWS principal**, separate from agent-api's and the executor's. Part 3's `check_profiles` pattern applies: compose passes the other two profiles, and the service refuses to start if its own matches either. The check is skipped on ECS or EKS role credentials. Lessons carried over from part 3:
- the image includes `botocore[crt]`;
- `~/.aws` is mounted read-only, except `~/.aws/login`, which is writable so the session token can refresh;
- credential-loading failures are reported as such, never as "AWS unreachable".

## 7. What runs, and how

### 7.1 The poller (every `HEALTH_POLL_SECONDS`, and on `/refresh`)

For each region in `DBOPS_AWS_REGIONS`, the poller:

1. **Resolves the managed set** with `dbops_core`'s `ScopeResolver` (ttl 0), so it uses the same rule as chat and the executor (my calls for Aurora):
   - **`/fleet` rows:** one row per standalone instance and one per Aurora cluster. Member instances are not separate rows, which matches the mock and the panel today.
   - **Members:** every member of a managed cluster is monitored, including members without their own tag (`tagged=False`). Their instance-level metrics are checked, and they get `dbops-*` alarms. Alarms are CloudWatch objects, not database changes, so this doesn't conflict with part 3's option A.
   - **The cluster row:** the worst of its members' checks plus the cluster-level checks. Its evidence names the member, e.g. "prod-orders-db-2: CPU p95 91%".
   - **Identifiers:** endpoints that take an identifier also accept optional `region` and `kind` query parameters. An identifier that matches more than one managed database without them returns `409 ambiguous`. A member instance's identifier resolves to its cluster's row.
2. **Reads RDS:**
   - status, class, engine;
   - `AllocatedStorage`, `MaxAllocatedStorage`, `BackupRetentionPeriod` and `LatestRestorableTime`;
   - the `env` tag;
   - pending maintenance actions;
   - whether Performance Insights is enabled.
3. **Reads CloudWatch with `GetMetricData`**, batched per region. It fetches:
   - the last hour at 1-minute resolution;
   - the trailing 7 days as hourly means, for the baseline;
   - the last 14 days as daily values, for the storage forecast.

   Metrics:

   | Check | Instances | Aurora members |
   |---|---|---|
   | CPU | `CPUUtilization` | `CPUUtilization` |
   | Freeable memory | `FreeableMemory` | `FreeableMemory` |
   | Connections | `DatabaseConnections` | `DatabaseConnections` |
   | Storage | `FreeStorageSpace` | `FreeLocalStorage`, for local temp only (§7.3) |
   | Latency | `ReadLatency` and `WriteLatency` (seconds, converted to ms) | `ReadLatency` and `WriteLatency` (seconds, converted to ms), and `CommitLatency` (milliseconds) |
4. **Reads Performance Insights** where it is enabled: the share of `db.load.avg` by `db.sql_tokenized` over the last hour, and the top 5 statements with their text, truncated to 500 characters. Where it isn't enabled, the rules that need it say so in their evidence instead of guessing.
5. **Evaluates** checks, the baseline, the forecast, the score and the recommendations (§7.3–§8).
6. **Writes** one `health_current` row per database, all in a single transaction, plus a `health_polls` row.

A database's checks that fail with an AWS error don't fail the whole poll. That database is marked `data_incomplete` and the error is logged. Credential failures fail the poll and are logged as such (§6).

### 7.2 Percentages that need a denominator

The thresholds are percentages, but CloudWatch reports raw values. The denominators:
- **Connections:** `max_connections` comes from the instance's DB parameter group, read with `DescribeDBParameters`. When it is a formula such as `{DBInstanceClassMemory/9531392}`, it is evaluated with the class's memory.
- **Freeable memory and the formula above:** class memory comes from a table, `class_memory.yaml` in the package, covering the `db.*` classes AWS lists. An unknown class leaves memory-based checks as "unknown" and logs it. It never guesses (my call).
- **Storage used:** `AllocatedStorage − FreeStorageSpace`. With storage autoscaling on, both "used %" and "full" are measured against `MaxAllocatedStorage`. Aurora cluster storage grows automatically to 128 TiB, so `storage_used_pct`, the forecast and `days_to_full` are `null` for Aurora.

### 7.3 Checks

Each check produces `ok | warning | critical | unknown`, compared against the §6 thresholds. Latency uses the worse of read and write; Aurora also considers commit latency. Every non-ok check records its evidence: the metric, value, threshold and window.

| Check | Measure | Notes |
|---|---|---|
| `cpu` | p95 of the last hour of `CPUUtilization` | |
| `memory` | freeable memory as % of class memory, minimum over the last hour | direction below |
| `connections` | maximum over the last hour as % of `max_connections` | |
| `latency` | p95 over the last hour, in ms | |
| `storage` | used % now, and days to full ≤ `alert_days_to_full` gives critical | instances only |
| `status` | RDS status: storage-full, failed, incompatible-* or inaccessible-encryption-credentials give critical; maintenance, modifying, rebooting, backing-up or upgrading give warning | |
| `backups` | retention 0 gives critical; latest restorable time more than 24 h old gives warning | |
| `maintenance` | a forced maintenance action due within 7 days gives warning | |
| `alarms` | a `dbops-*` alarm in ALARM gives its own level: a critical-level alarm gives critical, a warning-level alarm gives warning. The user's own alarms carry no level, so they give warning (my call) | the open-alarm count in `/fleet` |
| `anomaly` | the baseline (§7.5) flags CPU, connections, latency or memory | warning |

### 7.4 Score, status and reason

- **Sub-scores:** `ok = 100`, `warning = 65`, `critical = 25`. `unknown` is not counted.
- **Score:** the minimum sub-score, or 100 when every check is ok. This keeps the score consistent with the panel's bands, part 1's ≥80 / 50–79 / <50, and with its status rule.
- **`reason`:** the evidence of the worst check, first by severity and then in table order. For example "CPU p95 91% (critical ≥ 85%)" or "Storage full in 9 days".
- The panel's existing status rule (fleet-panel spec) keeps working unchanged.

(My call: discrete sub-scores keep the number explainable. A continuous score can come later without a contract change.)

### 7.5 Baseline anomaly

- **Metrics:** CPU, connections, latency and freeable memory.
- **Window:** hourly means over the trailing window. `window_days` is 7, shrinking to the history available, with at least `min_hours`, 24.
- **Test:** `|latest hour mean − window mean| > sigma × window stddev`, with sigma 3. A stddev of 0 never flags.
- **Before 24 h of history:** the anomaly is `unknown` and the panel says "baseline building (n h of 24)".
- Anomalies are warnings and feed the "Investigate high CPU" rule.

### 7.6 Storage forecast

- **Fit:** daily maxima of used bytes over the last `fit_days`, 14, fitted with least squares. With fewer than 2 daily points, but at least 24 h of data, it uses hourly points.
- **Result:** `days_to_90_pct` and `days_to_full`, rounded down. They are `null` when the slope is ≤ 0, there's under 24 h of history, or the database is Aurora.
- **`trend_gb_per_day`:** the slope in GB per day.

### 7.7 Alarm reconciler (after every poll)

**Desired alarms.** For each managed database, the desired set is:
- one alarm per (metric, level) for CPU, freeable memory, connections, read latency and write latency (and Aurora commit latency), plus storage on instances. Levels are warning and critical;
- one CPU anomaly-detection alarm with a band of 3.

Each alarm:
- uses `period_seconds`, `evaluation_periods` and `datapoints_to_alarm` from §6, and `TreatMissingData=notBreaching` (my call);
- converts thresholds to raw units for that database. For example, storage at 80% becomes free bytes below 20% of capacity, and connections at 75% becomes 0.75 × `max_connections`;
- is named `dbops-<region>-<kind>-<identifier>-<metric>-<level>`, truncated by hashing if it exceeds CloudWatch's 255-character limit;
- is tagged `dbops:managed-by=health-analytics` and `dbops:database=<identifier>`;
- sends no alarm actions. Notifications go through EventBridge, not alarm actions.

**Reconciling.** Each run lists existing `dbops-*` alarms, using `DescribeAlarms` with that prefix, then:
- creates missing alarms;
- updates alarms whose settings differ, for example after a resize or a storage change;
- deletes `dbops-*` alarms whose database is no longer managed;
- never touches an alarm without the `dbops-` prefix.

**Safety (my call).** Three rules stop a bad scope read from wiping every alarm while still removing alarms for databases that really left:
- If the scope read failed, the reconciler does nothing.
- A database's alarms are deleted only after it has been absent from the managed set in **two consecutive successful polls**, about 10 minutes. `health_current` keeps a `missing_since_poll` marker for this.
- If a successful read returns an **empty** managed set while `dbops-*` alarms exist, nothing is deleted, the incident is logged, and an audit row `alarms.delete_skipped` is written. The usual cause is a misconfigured scope tag. Deleting resumes when a non-empty set is read, or when an operator runs the reconciler with `--allow-empty`.

### 7.8 Alert worker

The alert worker long-polls the SQS queue. Each message is a CloudWatch alarm state change for a `dbops-*` alarm; the EventBridge rule filters on that prefix. For each message it:

1. **Records** an `alerts` row: alarm name, database, metric, level, new state, previous state, time, and the reason text from CloudWatch.
2. **Updates the panel immediately.** It sets the database's `alarms` check in `health_current` and recomputes the score, status and reason, so the panel shows it at its next 10-second reload.
3. **Writes an audit row** with user `health-analytics` and action `alert.fired` (ALARM) or `alert.resolved` (OK), with the metric in `tool` and the database in `database`.
4. **Publishes to SNS** unless an alert for the same (database, metric, level) went out within `cooldown_minutes`. The message has a plain subject, for example `[CRITICAL] prod-orders-db CPU 91%`, and a body with the evidence and a link hint. OK transitions publish "resolved" under the same cooldown rule.
   - **Suppressed transitions aren't lost (my call).** The cooldown key is (database, metric, level), whatever the state.
   - When the cooldown ends, the alert worker checks each key that had suppressed transitions. If the latest state differs from the last one sent, it publishes that state once, for example "still firing" after a flap.
   - Pending keys are found from the `alerts` table (`published=false`), and each is claimed with a row lock, so it's safe across replicas.
   - So subscribers never sit on a "resolved" while the alarm is in fact firing.
5. **Deletes the SQS message** only after steps 1–4 commit. The steps are idempotent: a redelivered message, matched on the SQS message ID, records nothing twice. Messages that keep failing go to the template's DLQ.

## 8. Recommendations

### 8.1 Shape

`{title, severity, evidence[], suggested_action}`. Severity is `info | warning | critical`. Evidence entries are plain strings that each name a value and its source, for example "CPU p95 over 24 h: 88% (CloudWatch)".

### 8.2 Rules in part 4

| Rule | Fires when | Severity |
|---|---|---|
| Increase storage or enable storage autoscaling | storage used ≥ 80%, or days to full ≤ 14 (instances) | critical when ≥ 90% or ≤ 14 days, otherwise warning |
| Upgrade instance size | CPU ≥ 85% sustained 24 h (hourly means all ≥ 85), and no single statement holds > 50% of PI load over the window | warning |
| Investigate high CPU | CPU p95 ≥ 70%, or a CPU baseline anomaly. Evidence includes the top 5 statements from PI | warning, or critical at ≥ 85% |
| Add a connection pooler (RDS Proxy or PgBouncer) | connections ≥ 75% of `max_connections`. In part 4 the "many idle sessions" condition is not checked; the evidence says so | warning |
| Enable automated backups | backup retention = 0 | critical |

Where PI is disabled, "Upgrade instance size" and "Investigate high CPU" still fire on the CloudWatch evidence. Their evidence then says "Performance Insights is off; top statements unavailable".

### 8.3 Deferred to part 5 (they need a database login)

- Create an index (seq scan on a large table under a selective filter).
- Review or terminate long-running transactions (> 5 min).
- Find the blocking session (blocked sessions above threshold).
- Archive old records.
- The "idle sessions" refinement of the pooler rule.

## 9. API (contract changes to `contracts/health-analytics.yaml`)

Most changes are additive. Section 9.1 also makes three fields nullable, which is **not** additive; the frontend and the mock are updated in the same part (my call).

### 9.1 `/fleet` rows

`FleetDatabase` gains:
- `status` (`OK | WARNING | CRITICAL`), computed by the service with the panel's existing rule;
- `reason` (string, or null when OK);
- `data_incomplete` (bool).

`Storage` gains `days_to_90_pct` (integer or null) and `used_pct` (number or null). `/fleet` and `/fleet/summary` serve from `health_current`.

**Fields that become nullable** (a breaking change, made together with the frontend and the mock):
- `Storage.free_gb` and `Storage.trend_gb_per_day`: null for Aurora, and for instances whose storage metrics are unknown.
- `Alarm.threshold`: null for anomaly-detection alarms. Their `description` says "outside the 3σ anomaly band".

**`env`:** stays a required string. It is `"untagged"` when the env tag is missing.

**Frontend:** `fleet_status.py` and the panel treat null storage as "no storage signal". They already handle a null `days_to_full`.

**Staleness (my call).** When the newest successful poll is older than 3 poll intervals, `/fleet` and `/fleet/summary` return `503 stale` with the as-of time. The panel then shows its "unavailable" state rather than stale data, as part 1 §8.7 requires.

### 9.2 `/fleet/{identifier}/alarms`

Returns every CloudWatch alarm on that database: DB Ops' own `dbops-*` alarms and the user's other alarms on its metrics. The list comes from the last poll plus any alert-worker updates. It keeps the existing `Alarm` shape. It returns 404 for a database that isn't managed.

### 9.3 New: `GET /fleet/{identifier}/recommendations`

Returns the list from §8.1, most severe first, from the last poll. Returns 404 when the database isn't managed.

### 9.4 Reports and `/refresh`

- **`POST /reports/fleet-health`:** health-analytics writes the report into Postgres `reports` / `report_files` (md and csv, built from `health_current`, including recommendations) with `created_by` set to the caller. agent-api serves it like the other reports. The agent-api fleet bridge is deleted.
- **`POST /refresh`:** wakes the poller. The once-a-minute limit is kept in Postgres, so it holds across replicas, and returns `429 rate_limited` as today.

### 9.5 Health

`/healthz` returns 503 unless the database is reachable and all three threads are alive, the same as the executor.

## 10. Data (new tables, migration `0003`)

| Table | Contents |
|---|---|
| `health_current` | one row per (region, kind, identifier): the `FleetDatabase` payload as jsonb, the per-check results and evidence, the recommendations, the alarm list, and `polled_at` |
| `health_polls` | one row per poll: start and end time, ok or failed, error summary, database count |
| `alerts` | id, SQS message ID (unique), alarm name, database key, metric, level, state, previous state, `at`, reason, `published` (bool), `published_at` |
| `refresh_requests` | the time of the last `/refresh` (the rate limit) |

Audit rows use the existing `audit` table. Reports use the existing `reports` tables.

## 11. Chat: the `get_database_health` tool (agent-api)

- **Input:** the identifier. It is resolved through agent-api's scope, so out-of-scope names are refused as today.
- **Output:** the database's `/fleet` row and its recommendations, from health-analytics over HTTP with the caller's identity headers.
- **Access:** read-only and offered to every role.
- The system prompt gains one line: use this tool for "why is X red / what should I do about X" questions. It must not propose changes unless the user asks.

## 12. Frontend

- **Panel rows** show the API's `reason` when present. The current client-side reason stays as the fallback, for the mock.
- **Row expansion:**
  - alarms, as today;
  - a **Recommendations** section, with one card per recommendation: a severity badge, the title, the evidence as a list, and the suggested action;
  - "baseline building (n h of 24)" while the baseline is short;
  - "some checks couldn't read AWS" when `data_incomplete`.
- **Alert history** on Audit & reports is the existing audit view filtered to user `health-analytics`. Add a "Show alerts" shortcut that sets that filter (my call). There's no new endpoint.

## 13. IAM: health-analytics' policy (`services/health_analytics/iam-policy.json`)

| Actions | Resource and conditions |
|---|---|
| `rds:Describe*`, `rds:ListTagsForResource` | `*` (read) |
| `cloudwatch:GetMetricData`, `cloudwatch:DescribeAlarms`, `cloudwatch:DescribeAlarmsForMetric`, `cloudwatch:ListTagsForResource` | `*` (read) |
| `pi:GetResourceMetrics`, `pi:DescribeDimensionKeys`, `pi:GetDimensionKeyDetails` | `arn:aws:pi:*:*:metrics/rds/*` (read) |
| `cloudwatch:PutMetricAlarm`, `cloudwatch:DeleteAlarms`, `cloudwatch:TagResource` | only `arn:aws:cloudwatch:*:*:alarm:dbops-*` |
| `sqs:ReceiveMessage`, `sqs:DeleteMessage`, `sqs:GetQueueAttributes`, `sqs:ChangeMessageVisibility` | the queue ARN in each managed region (`arn:aws:sqs:*:*:dbops-health-alerts*`) |
| `sns:Publish` | the template's topic ARN |

**No RDS write action of any kind.** A test asserts that:
- the only write actions are on `alarm:dbops-*`, the queue and the topic;
- no `rds:` action other than `Describe*` and `ListTagsForResource` appears;
- there is no `*` action.

The template's own resources (rule, queue, topic, queue policy) are created by the admin who deploys it, not by health-analytics.

## 14. Testing

- **Unit tests:**
  - every check, with boundaries at each threshold and direction;
  - percentage denominators, including the `max_connections` formula and an unknown class;
  - the baseline: no history, 24 h, 7 days, and stddev 0;
  - the forecast: rising, flat, falling, under 24 h, autoscaling, Aurora;
  - the score and reason;
  - each recommendation rule, with PI on and off.
- **Fakes** extending part 3's FakeRds: `FakeCloudWatch` (metric series, alarms CRUD, describe with prefix), `FakePI`, `FakeSQS` and `FakeSNS`. No test calls AWS.
- **Reconciler tests:**
  - creates on a new database and deletes on untag;
  - updates after a class or storage change;
  - never touches non-`dbops-*` alarms;
  - does nothing when the scope read fails;
  - the half-deletion guard;
  - names over 255 characters.
- **Alert-worker tests:**
  - redelivery is idempotent;
  - the cooldown applies per (database, metric, level, state);
  - the panel is updated immediately;
  - audit rows are written;
  - when SNS fails, the message is not deleted and is retried.
- **Contract tests** for every endpoint, including the new recommendations endpoint and `503 stale`, and for the mock: it must stay a valid implementation of the extended contract.
- **Smoke script** `scripts/smoke_health.py`, run by hand against a real account with the template deployed and one tagged database. It:
  - waits for alarms to appear;
  - forces a CPU alarm by temporarily lowering its threshold, using a `--force-alarm` mode that only touches `dbops-*`;
  - checks that the SQS → alert → SNS → panel path works;
  - restores the alarm.

## 15. Verify on a real account first (spikes at the start of the build)

Like part 3, these run as throwaway checks with the `default` profile, on one small tagged instance and one Aurora cluster, deleted afterwards:

1. **Anomaly alarm:** does `PutMetricAlarm` with an `ANOMALY_DETECTION_BAND(m1, 3)` metric work on its own, or does it need `PutAnomalyDetector`? Which IAM actions does it need?
2. **EventBridge:** the event pattern and payload for CloudWatch alarm state changes with an `alarmName` prefix filter, delivered to SQS.
3. **Performance Insights:** the `GetResourceMetrics` and `DescribeDimensionKeys` responses for top SQL on Postgres and MySQL, the PI resource ID to use, and how a PI-disabled instance responds.
4. **`max_connections`:** how the default formula appears in `DescribeDBParameters` for Postgres and MySQL, Aurora included.
5. **Aurora metrics:** confirm which apply (`FreeLocalStorage`, `CommitLatency`, `VolumeBytesUsed`) and at which level, cluster or instance.

Results are written into this section before the dependent code is built.

### Results (run 2026-12-08, `scripts/spikes/spike_health.py`, profile `default`, us-east-1)

1. **Anomaly alarm.** `PutMetricAlarm` with `m1` (CPUUtilization, Average, 60 s) and `ad1 = ANOMALY_DETECTION_BAND(m1, 3)`, `ThresholdMetricId="ad1"`, `GreaterThanUpperThreshold` succeeded with **no prior `PutAnomalyDetector`**. CloudWatch created the detector itself (`describe_anomaly_detectors` then showed one for the metric, `StateValue: PENDING_TRAINING`). `iam:SimulateCustomPolicy` with only `cloudwatch:PutMetricAlarm` and `cloudwatch:TagResource` on `alarm:dbops-*` allowed both. The same policy gave `implicitDeny` for `PutAnomalyDetector` and `DeleteAnomalyDetector`, which I did not exercise. Caveat: the spike ran as an admin, so whether the caller needs extra permission for the auto-created detector is not proven (the simulator cannot model it). **Decision:** see the decision record below. Auto-created detectors are not deleted with the alarm, so the reconciler's alarm delete leaves a detector behind; deleting it needs `DeleteAnomalyDetector`, which is a write outside `alarm:dbops-*` (the action has no resource-level scoping) and is not in the §13 policy. Leaving it is believed harmless; not verified. It should be accepted deliberately.
2. **EventBridge.** Rule pattern `{"source":["aws.cloudwatch"],"detail-type":["CloudWatch Alarm State Change"],"detail":{"alarmName":[{"prefix":"dbops-spike-"}]}}` with an SQS target (queue policy: `events.amazonaws.com` may `sqs:SendMessage` with `aws:SourceArn` = the rule ARN) delivered both transitions; the prefix filter works. Messages are the raw event as the SQS body (no SNS-style wrapper). Two messages for a flap can arrive in either order, so Task 11 should order by `detail.state.timestamp`. Raw OK event (ALARM looked the same with the two states swapped):

   ```json
   {"version":"0","id":"acad8aa6-...","detail-type":"CloudWatch Alarm State Change","source":"aws.cloudwatch",
    "account":"<account>","time":"2026-12-09T00:29:13Z","region":"us-east-1",
    "resources":["arn:aws:cloudwatch:us-east-1:<account>:alarm:dbops-spike-events"],
    "detail":{"alarmName":"dbops-spike-events",
      "state":{"value":"OK","reason":"spike OK","timestamp":"2026-12-09T00:29:13.587+0000"},
      "previousState":{"value":"ALARM","reason":"spike ALARM","timestamp":"2026-12-09T00:29:10.495+0000"},
      "configuration":{"metrics":[{"id":"a4d12c19-...","metricStat":{"metric":{"namespace":"AWS/RDS",
        "name":"CPUUtilization","dimensions":{"DBInstanceIdentifier":"dbops-spike-pg"}},"period":60,"stat":"Average"},"returnData":true}]}}}
   ```

   **Field paths Task 11 parses:** alarm name `detail.alarmName`; new state `detail.state.value` (`OK|ALARM|INSUFFICIENT_DATA`); reason `detail.state.reason`; time `detail.state.timestamp` (event `time` is second-resolution); previous state `detail.previousState.value`; database and metric from `detail.configuration.metrics[0].metricStat.metric` (`name`, and `dimensions` as an **object** `{"DBInstanceIdentifier": ...}`, not a list). For anomaly alarms `metrics[]` holds `m1` and `ad1` (an `expression` entry), so take the entry that has `metricStat`. `detail.state.reasonData` is a JSON **string** present on real (non-manual) transitions. There are no alarm tags in the event, so the level (warning or critical) and database come from the alarm name or a `DescribeAlarms` lookup. Alarm names are in `resources[0]` as an ARN too. A brand-new alarm sends `INSUFFICIENT_DATA` to `OK` with `previousState.reason` "Unchecked: Initial alarm creation" (the anomaly alarm produced this within about a minute), so the worker must handle first-state events.
3. **Performance Insights.** The identifier is `DbiResourceId` (`db-` + 26 characters), never the DB identifier: `Identifier=<DBInstanceIdentifier>` returned `NotAuthorizedException`. PI was enabled on the t4g.micro Postgres with `EnablePerformanceInsights=True`, retention 7 days, `ApplyImmediately`; the instance showed `configuring-enhanced-monitoring` for a few minutes before `PerformanceInsightsEnabled` turned true. `GetResourceMetrics` (`db.load.avg`, 60 s) returned `{"AlignedStartTime","AlignedEndTime","Identifier":"db-...","MetricList":[{"Key":{"Metric":"db.load.avg"},"DataPoints":[{"Timestamp":...,"Value":0.0},...]}]}`. `DescribeDimensionKeys` (`db.load.avg`, group `db.sql_tokenized`, limit 5) on the idle instance returned `{"AlignedStartTime","AlignedEndTime","Keys":[]}` (no statements, since the spike database is private and idle, so the per-key shape was **not observed**; per the API it is `Keys[]` of `{"Dimensions":{"db.sql_tokenized.statement":...,"db.sql_tokenized.id":...},"Total":<float>,"Partitions":[...]}`, to be confirmed in the smoke script). On the PI-disabled Aurora member both calls return `NotAuthorizedException: The specified resource is not authorized for this account`, so "PI not enabled" is detected from `PerformanceInsightsEnabled` on `DescribeDBInstances`, and this error is treated as "PI unavailable". **PI share formula Task 8 uses:** `share_i = Keys[i].Total / total_load`, where `total_load` is the mean of the `db.load.avg` datapoints from `GetResourceMetrics` over the same window (not the sum of the limit-5 keys, which under-reports the denominator). A zero total means "no load" and no shares are computed. Both calls work with only `pi:GetResourceMetrics` and `pi:DescribeDimensionKeys` on `arn:aws:pi:*:*:metrics/rds/*`.
4. **`max_connections`.** `DescribeDBParameters` returns the raw string **`LEAST({DBInstanceClassMemory/9531392},5000)`** for both `default.postgres18` (db.t4g.micro) and the Aurora PostgreSQL member's `default.aurora-postgresql17` (db.t4g.medium); `DescribeDBClusterParameters` for the Aurora cluster group returns the identical string. `Source: system`, `ApplyType: static`, `ApplyMethod: pending-reboot`, `IsModifiable: true`. A custom parameter group would give a plain integer string (e.g. `"200"`) or another formula. The parser must handle: `LEAST(...)`, a bare `{DBInstanceClassMemory/N}`, and integers. MySQL was not run (the brief limited the spike to Postgres and Aurora PostgreSQL); the MySQL default is `{DBInstanceClassMemory/12582880}`. `DescribeDBParameters` accepts `Filters=[{"Name": "parameter-name", "Values": ["max_connections"]}]` and then returns just that parameter (verified 2026-12-08; `aws.py` uses it); results still come in pages, so follow `Marker`.
5. **Aurora metrics.** `FreeLocalStorage` and `CommitLatency` exist at the instance level (`DBInstanceIdentifier`), at the cluster level (`DBClusterIdentifier`) and with `Role` + `DBClusterIdentifier` (WRITER). Use `DBInstanceIdentifier` for member checks as in §7.1. `FreeStorageSpace` exists for the standalone instance only (`DBInstanceIdentifier`). **`VolumeBytesUsed` was not listed at all** in `AWS/RDS` for this account or these clusters (including `RecentlyActive=PT3H`), so nothing depends on it: Aurora `storage_used_pct`, the forecast and `days_to_full` stay `null` per §7.2. Metrics of earlier spikes' deleted restore targets still appear in `ListMetrics` for up to two weeks, so filter by the identifiers from `DescribeDBInstances`.

**Decision record (anomaly detectors).** Per the spike, creating an anomaly alarm needs no write outside `alarm:dbops-*` (ran as admin; not yet confirmed under the restricted policy; the smoke run checks it). The auto-created anomaly detector outlives its alarm, and deleting it would need `cloudwatch:DeleteAnomalyDetector`, which cannot be scoped to `dbops-*`. Decision (controller ruling): health-analytics does not call `PutAnomalyDetector` or `DeleteAnomalyDetector`, the §13 IAM policy omits them (the row "if anomaly alarms need them" is therefore dropped), and leftover detectors are documented in `scripts/spikes/README.md` for an admin to remove.

**Not run for MySQL.** The MySQL items (top SQL via PI, and the `max_connections` formula) were not run. The MySQL formula quoted above is unverified; a form the parser does not recognise resolves to "unknown", never a guess.

## 16. Left to the builder

- Module layout inside `services/health_analytics`.
- `GetMetricData` batching and paging.
- Exact SNS message wording within §7.8.
- The class-memory table's source and format.
- The CloudFormation template's names and parameters within §5.

## 17. Out of scope

- In-database checks and the four rules that depend on them (part 5).
- Automatic remediation, and change requests created from recommendations.
- Real login.
