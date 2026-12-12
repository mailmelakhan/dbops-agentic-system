# DB Ops part 5: slow queries and session health: design

Status: approved 2026-12-12

This builds on:
- [Part 1](2026-11-14-db-ops-frontend-design.md): architecture, contracts and the frontend rules (§8.2).
- [The fleet panel](2026-11-16-fleet-panel-design.md).
- [Part 4](2026-12-05-health-analytics-design.md): health-analytics, its poller, checks, recommendations, reports and IAM.

Where this document says nothing, those specs still hold.

## 1. Intent

The panel tells a DBA that a database is unhealthy (CPU, latency, connections) but not **which queries are slow**. That is the main gap (user).

The people who use this are the **DBA team**. When they find a slow query, they **tell the app team that owns it** (user). So part 5 has to:
- make slow statements visible, both fleet-wide and per database;
- flag a database in the panel when one of its statements crosses a threshold;
- give the DBA everything they need to hand the problem to the right app team: the statement, its numbers, who runs it, and the window.

Part 5 also covers three session signals that part 4 deferred, because Performance Insights counters provide them without a database login (user): **blocked sessions**, **transactions held open** (Postgres), and **idle sessions** (for the connection-pooler rule). See §8.4–§8.6.

Part 5 replaces part 4's planned "part 5" (in-database checks through a database login). What still needs a login, mainly per-table checks, moves to a later part (§3).

## 2. Decisions taken in conversation

| Topic | Decision | By |
|---|---|---|
| What part 5 is for | Slow-query visibility. The original in-database checks are not the driver | user |
| Who uses it | The DBA team, who pass findings to the owning app team | user |
| Source | Performance Insights per-statement statistics. No database login, no network path into VPCs, no monitoring user | my proposal, not objected to |
| How a DBA learns of it | **Option 2 + list.** A threshold check flags the database in the panel, plus a fleet-wide list to browse | user |
| Build shape | **Approach A.** The poller fetches the stats every poll and stores them in Postgres for 7 days; the check, list and reports read the stored rows | user |
| "Slow" | Covers both: a statement that is slow on each call, and one that is cheap but so frequent it dominates load. The list can rank either way; the check uses time per call | my proposal, not objected to |
| Who ran it | Each statement shows the database users that ran it, from PI | my proposal, not objected to |
| Handoff | A slow-query report on Audit & reports, for the DBA to send to the app team | my proposal, not objected to |
| Paging | None. Slow queries reach the panel, not SNS | my proposal, not objected to |
| Statement text | **Option a.** Only PI's tokenized text, possibly shortened; raw SQL is never read (§6.3) | user |
| Aurora rows | One row per member instance on the page and in the API; merged per cluster in the app-team report (§9.3) | user |
| Session signals | Add blocked sessions, transactions held open and idle sessions, from PI counter metrics (§6.6, §8.4–§8.6) | user |

## 3. Goals, non-goals, anti-goals

**Goals**
- A DBA can open a fleet-wide list of the slowest statements over the last hour, 24 hours or 7 days, and filter it by env, engine, region and database.
- A database whose statement crosses the slow-query threshold shows warning or critical in the panel within one poll, with the statement in its `reason`.
- Every slow statement shows: the statement text (tokenized), average time per call, calls per second, rows per call, share of database load, the database users that ran it, the top waits, and the window the numbers cover.
- A DBA can generate a slow-query report for one database or one env and download it as md or csv to send to an app team.
- A database with sessions blocked on locks, or (Postgres) a transaction left open and idle, shows warning or critical in the panel within one poll, using part 4's `blocked_sessions` and `longest_txn_seconds` thresholds, which become active.
- The connection-pooler recommendation checks idle sessions, as part 4's rule originally intended.

**Non-goals (this part)**
- Database logins and the checks that need them: Postgres seq-scan counts, per-table old-row buildup, the age of a transaction that is actively running (PI gives its age only in transaction IDs, not seconds), and which session blocks which.
- Transaction age on MySQL: PI has no counter for it. The check is `unknown` on MySQL, with that reason.
- CloudWatch alarms or SNS for the session signals. PI counters aren't CloudWatch metrics, so these reach the panel at the next poll, not within seconds.
- Regression detection ("this statement got 4× slower since Tuesday"). The 7 days of stored samples make it possible later (option 3 from the conversation).
- Slow-query logs, execution plans and EXPLAIN.
- SNS alerts or CloudWatch alarms for slow queries.
- Assigning statements to app teams automatically. The database user is shown; mapping users to teams is the DBA's job.

**Anti-goals: these count as failures even if everything else works**
- Untokenized SQL (with literal values, which can hold customer data) stored or shown anywhere. Only `db.sql_tokenized` is read.
- A slow-query reading from a database outside the managed set.
- Showing stale numbers as current (part 1 §8.7). The list and the panel say what window and as-of time they cover.
- A database with PI off, or without per-statement stats, that looks healthy because nothing was found. It must say "slow-query data unavailable" and why.
- A slow-query flag without the statement and numbers behind it.
- A session check that shows `ok` on an engine or version where PI doesn't provide its counter. It must be `unknown`, with the reason.

## 4. Approaches

### 4.1 How a DBA learns of slow queries (decided: 2 + list)

| | Approach | Outcome |
|---|---|---|
| 1 | A fleet-wide list only, browsed on the DBA's own schedule | Taken as part of the choice |
| **2** | **A threshold check that flags the database in the panel** | **Chosen, with the list from 1** |
| 3 | Flag only what's new or worse, against each statement's own baseline | Deferred: most work. The stored samples allow it later |

### 4.2 Build shape (decided: A)

| | Approach | Outcome |
|---|---|---|
| **A** | **The poller fetches per-statement stats each poll and stores them for 7 days; check, list and reports read Postgres** | **Chosen**: fits part 4's poller and Postgres pattern; a morning review sees overnight problems; the list never waits on AWS |
| B | The poll evaluates the threshold only; the list calls PI live | Rejected: a fleet-wide list costs PI calls per instance per page load, and shows nothing when AWS is unreachable |
| C | Engine slow-query logs in CloudWatch Logs | Rejected: needs parameter-group and log-export changes on every database (executor territory), engine-specific parsing and log storage cost |

### 4.3 In-database signals (from part 4)

Part 4 deferred option B (a read-only login per database) to "part 5". The conversation found that the real need is slow queries, which PI covers without a login, and that PI counters also cover blocked sessions, idle sessions and (Postgres) idle open transactions. Option B moves to a later part, unscheduled, for what's left: per-table checks and blocker identification.

## 5. What changes

```
health-analytics poller ──▶ PI DescribeDimensionKeys (db.sql_tokenized, with stats, partitioned)
                         └─▶ Postgres: slow_query_samples, slow_query_statements
                                   ▲
       /slow-queries, /fleet/{id}/slow-queries, /reports/slow-queries
                                   ▲
      frontend: Slow queries page, panel row expansion · agent-api: get_database_health
```

- **health-analytics:** the poller reads more from PI (§6), stores samples (§7), runs new `slow_queries`, `blocked_sessions` and `open_transactions` checks, adds two recommendations and refines the pooler rule (§8), and serves new endpoints and a new report (§9).
- **migrate:** migration `0004` adds two tables (§7).
- **agent-api:** `get_database_health` includes the database's slow statements (§10); the `Report.kind` enum gains `slow_queries`.
- **frontend:** a new **Slow queries** page and a slow-statements section in the panel's row expansion (§11).
- **mock-backend:** implements the new endpoints so the frontend's tests keep running against it.
- **IAM:** one read action added, `pi:ListAvailableResourceMetrics`, on the same `arn:aws:pi:*:*:metrics/rds/*` resource, so the poller asks each instance which counters it has (§6.6) (my call). `pi:DescribeDimensionKeys` and `pi:GetResourceMetrics` are already granted. `pi:GetDimensionKeyDetails` stays ungranted: part 4's spec listed it, but the shipped policy doesn't grant it, and part 5 must not use it (§6.3). `tests/test_iam_policy.py` is updated to pin the new list.

## 6. Reading Performance Insights

### 6.1 Which databases

Every managed **instance** with PI enabled: standalone instances and every member of a managed Aurora cluster (PI is per instance). The rules for what's unavailable are part 4's (`PiReading.enabled` / `unavailable`), plus one more: PI is on but returns no per-statement stats for this engine or version. That gives `stats_unavailable`, with the reason shown in the panel.

### 6.2 The window

Each poll reads the window from the end of the last window stored for that instance to now, capped at 1 hour (my call). Windows don't overlap, so samples can be added up across polls (§7.2). The first poll for an instance, and the first after a gap longer than an hour, reads the last hour.

### 6.3 Calls per instance per poll

1. **Statements with stats and users:** `DescribeDimensionKeys`, `Metric=db.load.avg`, `GroupBy` `db.sql_tokenized` with `Limit` 25 (PI's maximum), `PartitionBy` `db.user`, and `AdditionalMetrics` for the per-statement stats (§6.4).
2. **Statements by wait:** the same call with `PartitionBy` `db.wait_event`, no additional metrics. It gives the top waits per statement.
3. **Total load and session counters:** one `GetResourceMetrics` call over **this sample's window** at 60-second resolution, for `db.load.avg` (stored with the sample and used for load share, §7.2) and the session counters in §6.6.

Part 4's `PiReading.statements` (top 5 by load share, used by "Investigate high CPU" and "Upgrade instance size") is built from the **last hour of stored samples** (§7.2), not from the ~5-minute window of call 1, so it still covers an hour and part 4's rules behave as before (my call). Part 4's separate one-hour `DescribeDimensionKeys` call is removed. Until an instance has an hour of samples, the top 5 covers what's stored.

**Statement text (decided: option a, user).** The text is `db.sql_tokenized.statement` exactly as `DescribeDimensionKeys` returns it: literal values replaced by `?`, and possibly cut short by PI. It is stored once per statement (§7.1). The poller never calls `GetDimensionKeyDetails`, because that call returns only untokenized `db.sql` with real values in it. Options considered:

| | Option | Outcome |
|---|---|---|
| **a** | **Shortened tokenized text from `DescribeDimensionKeys`** | **Chosen**: no raw SQL is ever read; no new permission. Long statements may reach the app team cut off; the statement ID, user and numbers help them find it |
| b | Read raw `db.sql`, tokenize it ourselves, discard the original | Rejected: briefly holds customer data, needs `pi:GetDimensionKeyDetails`, and a tokenizer miss would leak values into forwarded reports |

Where the text was cut short by PI, the page and the report say "(text shortened by Performance Insights)".

### 6.4 Per-statement stats

PI's stat names differ by engine. The builder maps each engine's names onto one shape, `calls_per_sec`, `avg_ms_per_call` and `rows_per_call`, and verifies the names against AWS documentation for each engine family in the fleet:
- **Postgres family** (RDS for PostgreSQL, Aurora PostgreSQL): from `pg_stat_statements`, for example `db.sql_tokenized.stats.calls_per_sec.avg`, `db.sql_tokenized.stats.total_time_per_call.avg` and `db.sql_tokenized.stats.rows_per_call.avg`.
- **MySQL family** (RDS for MySQL and MariaDB, Aurora MySQL): from `performance_schema`, for example `...stats.count_star_per_sec.avg`, `...stats.sum_timer_wait_per_call.avg` and `...stats.sum_rows_examined_per_call.avg`. MySQL also gives `...stats.sum_no_index_used_per_call.avg`, kept as `no_index_used_per_call` and shown when non-zero ("ran without an index").

Engines without per-statement stats (§6.1) still store statements with load share, users and waits, and null stats.

### 6.5 Failures

A PI error on one instance marks that database `data_incomplete`, as in part 4, and does not fail the poll. `NotAuthorizedException` gives `unavailable`, as in part 4 (R23).

### 6.6 Session counters

PI counter metrics, collected by PI once a minute. Names come from the AWS "Detailed Database Metrics" pages, with the Aurora lists checked at design time. The builder confirms the RDS (non-Aurora) lists the same way.

| Signal | Postgres family | MySQL family |
|---|---|---|
| Blocked sessions | `db.Locks.num_blocked_sessions`; if absent, `db.Transactions.blocked_transactions` | no session-count counter. Instead, the average active sessions on lock waits: `db.load.avg` grouped by `db.wait_event`, summing the row-lock and table-lock events (`synch/cond/innodb/row_lock_wait*`, `wait/lock/*`). Evidence also shows `db.Locks.innodb_row_lock_waits` |
| Transaction held open | `db.state.idle_in_transaction_max_time` (seconds), with `db.state.idle_in_transaction_count` as evidence | none (non-goal, §3) |
| Idle sessions | `db.state.idle_count` and `db.state.idle_in_transaction_count`, against `db.User.numbackends` | `db.Users.Threads_connected` minus `db.Users.Threads_running` |
| Deadlocks (evidence only) | `db.Concurrency.deadlocks` | `db.Locks.innodb_deadlocks` |

**Availability.** Counters vary by engine, version and whether it's Aurora. The poller calls `ListAvailableResourceMetrics` (`MetricTypes=["db"]`) for each instance once a day, keeping the result in memory, and requests only counters that exist. A signal whose counter is missing is `unknown`, with "Performance Insights doesn't report <counter> for <engine> <version>". A missing counter never reads as zero.

## 7. Data (migration `0004`)

### 7.1 Tables

| Table | Contents |
|---|---|
| `slow_query_statements` | one row per (region, PI resource ID, statement ID): the tokenized text as PI returned it, whether it looks shortened, engine, `first_seen`, `last_seen` |
| `slow_query_samples` | one row per (poll, instance, statement): region, instance identifier, cluster identifier (null if standalone), statement ID, `window_start`, `window_end`, `calls` (calls per second × window seconds), `total_ms` (calls × average ms per call), `rows`, `load_aas` (average active sessions), users as jsonb (`[{user, aas}]`, top 5), waits as jsonb (`[{wait_event, aas}]`, top 5), `no_index_used` (MySQL only) |

Keys use the PI resource ID (`DbiResourceId`), so a statement's history follows the instance even if the instance is renamed. The identifier is stored with each sample for display.

### 7.2 Aggregating a window

For any window (1 h, 24 h or 7 d), per instance and statement:
- `avg_ms_per_call = sum(total_ms) / sum(calls)`;
- `calls_per_sec = sum(calls) / window seconds`;
- `rows_per_call = sum(rows) / sum(calls)`;
- `load_share = sum(load_aas × sample seconds) / sum(total db load × sample seconds)`. The total load per sample is stored on the poll row, per instance (my call: a small `slow_query_windows` table, or a column on the sample; left to the builder);
- users and waits are added up by `aas × seconds` and the top 5 kept.

A statement that drops out of the top 25 in some windows is under-counted in those windows. This is a known limit (§12).

### 7.3 Retention

The poller deletes samples older than 7 days after each poll, and statements not seen for 7 days (my call). Deletion runs under the poller's existing advisory lock.

## 8. Checks and recommendations

### 8.1 Configuration

`config/health.yaml` gains the following (new values are my call; the DBA team should set their own):

```yaml
health:
  thresholds:
    # ...part 4's thresholds unchanged; these two become active:
    longest_txn_seconds:   {warning: 300, critical: 900}   # Postgres: longest idle-in-transaction
    blocked_sessions:      {warning: 5, critical: 20}
    slow_query_ms:         {warning: 1000, critical: 5000}
  slow_queries:
    min_calls_per_hour: 5      # ignore statements that ran fewer times than this in the last hour
    list_limit: 100            # rows the fleet list returns at most
  pooler:
    idle_share_min: 0.5        # the pooler rule needs at least this share of sessions idle
```

Validation follows part 4's rules: unknown keys, missing levels or warning > critical stop the service at startup. The comment in the shipped file that marks the two thresholds "part 5 (needs a database login)" is removed.

### 8.2 The `slow_queries` check

Added to `CHECK_ORDER` after `latency`. For an instance, over the **last hour** of stored samples:
- Take the statements with at least `min_calls_per_hour` calls.
- The value is the highest `avg_ms_per_call` among them, compared against `slow_query_ms`.
- **Evidence:** "Slow statement: 6.2 s per call, 40 calls in the last hour, user orders_svc: SELECT … FROM orders WHERE …" with the text cut to 120 characters in the reason. The full evidence is on the statement.
- `unknown` when PI is off, unavailable, or has no per-statement stats, with that reason. `unknown` doesn't count in the score (part 4 §7.4).
- **Aurora clusters:** the cluster row takes the worst member, and the evidence names it, as for other checks (part 4 §7.1).

The check feeds the score, status and `reason` like every other check.

### 8.3 New recommendation: "Review slow statement with the owning team"

| Fires when | Severity | Evidence | Suggested action |
|---|---|---|---|
| the `slow_queries` check is warning or critical | the check's level | per slow statement (up to 3): average time per call, calls in the last hour, rows per call, top users, top wait, and "ran without an index" when MySQL reports it | "Share the slow-query report with the team that owns user <user>." |

### 8.4 The `blocked_sessions` check and "Find the blocking session"

**Check.** It is added to `CHECK_ORDER` after `slow_queries`. The value is the **median of the per-minute values over the last 5 minutes** (§6.6), compared against `blocked_sessions` (my call). The median means at least 3 of the 5 minutes must be elevated, which matches part 4's 3-of-5 alarm rule and ignores one-minute spikes. Evidence: "Blocked sessions: 12 (median, last 5 min; warning ≥ 5)". On MySQL it reads "Sessions waiting on locks: 12 (average active sessions, …)". Aurora clusters take the worst member.

**Recommendation: "Find the blocking session"**

| Fires when | Severity | Evidence | Suggested action |
|---|---|---|---|
| `blocked_sessions` is warning or critical | the check's level | the blocked count; the statements with the most lock-wait load in the last hour, from the stored samples' waits (§7.1), with their users; the top lock wait events; deadlocks in the last hour when the counter exists | "DB Ops can't see which session holds the lock. On the database, run `pg_blocking_pids()` / `pg_locks` (Postgres) or `sys.innodb_lock_waits` (MySQL), then contact the team that owns the blocking user." |

### 8.5 The `open_transactions` check and "Review transactions left open" (Postgres)

**Check.** It is added after `blocked_sessions`. The value is the **highest** `db.state.idle_in_transaction_max_time` over the last 5 minutes, compared against `longest_txn_seconds`. Evidence: "Transaction idle and open for 1,240 s (3 sessions idle in transaction; critical ≥ 900 s)". It is `unknown` on MySQL ("Performance Insights has no transaction-age counter for MySQL") and wherever the counter is missing. It measures only transactions **idle** inside an open transaction, which is the usual app bug (a missing commit). A transaction that is actively running a long statement shows up in `slow_queries` instead (§3).

**Recommendation: "Review transactions left open"**

| Fires when | Severity | Evidence | Suggested action |
|---|---|---|---|
| `open_transactions` is warning or critical | the check's level | the longest idle time; the count idle in transaction; aborted idle-in-transaction sessions if any | "An application opened a transaction and stopped without committing. It holds locks and stops cleanup of old rows. Find it in `pg_stat_activity` (state `idle in transaction`) and tell the owning team. Setting `idle_in_transaction_session_timeout` limits the damage; that's a parameter change, not a DB Ops change type today." |

### 8.6 Idle sessions: refining "Add a connection pooler"

Idle sessions are not a check of their own (my call): many idle sessions aren't unhealthy by themselves. They complete part 4's pooler rule:
- **Idle share** = idle sessions ÷ all sessions, averaged over the last 5 minutes (§6.6). On Postgres, sessions idle in transaction count as idle.
- The rule now fires when connections ≥ 75% of `max_connections` **and** the idle share ≥ `idle_share_min`. With high connections but mostly busy sessions, a pooler wouldn't help, so the rule stays quiet. The high connections still show through the `connections` check.
- When the idle share is `unknown`, the rule fires as in part 4, and its evidence says "Idle sessions: unknown (<reason>)" instead of part 4's "Idle-session count not checked until part 5".
- Evidence gains "Idle sessions: 410 of 480 (85%, last 5 min, Performance Insights)".

### 8.7 Where session numbers show

The row expansion's evidence shows the session numbers for every instance with PI, even when they are ok: blocked, idle in transaction (Postgres), and idle share. This lets the DBA see the baseline.

## 9. API (additions to `contracts/health-analytics.yaml`)

All new fields and endpoints are additive.

### 9.1 `GET /slow-queries`

The fleet-wide list.
- **Query:** `window` (`1h | 24h | 7d`, default `24h`), `sort` (`avg_ms_per_call | load_share | calls_per_sec`, default `avg_ms_per_call`), and optional `env`, `engine`, `region`, `identifier`, `min_calls` (default `min_calls_per_hour` × window hours).
- **Response:** `{as_of, window_start, window_end, rows: [SlowStatement], unavailable: [{identifier, region, reason}]}`. `rows` has at most `list_limit` entries. `unavailable` lists the managed instances that contributed no data and why, so they aren't mistaken for healthy.
- **`SlowStatement`:** `identifier`, `cluster` (or null), `region`, `engine`, `env`, `statement_id`, `text`, `avg_ms_per_call`, `calls_per_sec`, `rows_per_call`, `load_share`, `users` (`[{user, share}]`), `waits` (`[{wait_event, share}]`), `no_index_used` (or null), `first_seen`, `last_seen`. Stats are null when the engine gives none.
- **Staleness:** `503 stale` when the newest successful poll is older than 3 poll intervals, as `/fleet` does.

### 9.2 `GET /fleet/{identifier}/slow-queries`

The same, for one fleet row. An Aurora cluster returns its members' statements, one row per member instance (user: the DBA needs to see which instance is slow). It accepts `region` and `kind` like the other `/fleet/{identifier}` endpoints, and returns 404 for an unmanaged database.

### 9.3 `POST /reports/slow-queries`

- **Body:** `{identifier?, region?, kind?, env?, window: "24h" | "7d"}`. One of `identifier` or `env` is required; neither gives `400`.
- Writes a report of kind `slow_queries` into Postgres `reports` / `report_files` (md and csv), with `created_by` set to the caller, as part 4 §9.4 does for fleet health.
- **The md report** is written to be forwarded to an app team: the database, window and as-of time at the top; then per statement (worst first, up to 25) the tokenized text in a code block (marked when PI shortened it), the statement ID, the numbers, the users, the waits, and a one-line note on what the numbers mean. The csv has one row per statement.
- **Aurora clusters (user).** A report for a cluster merges each statement across its members into one row: calls, time and rows are summed across members and the averages recomputed (§7.2), and a line lists the instances it ran on. Statements are matched across members by tokenized text (my call: PI's statement ID isn't guaranteed to match across instances). A report for an env merges per cluster the same way.
- agent-api's `Report.kind` enum gains `slow_queries`.

### 9.4 `/fleet` and recommendations

No shape change to existing fields. The new checks show up through `reason`, `status`, `health_score` and `/fleet/{identifier}/recommendations`.

`/fleet/{identifier}/recommendations` gains an additive `sessions` object, null without PI: `{blocked, blocked_source: "counter" | "lock_wait_load", idle_in_txn_max_seconds, idle_in_txn_count, idle_share, as_of}`. A field is null when its counter is unavailable, and `unavailable_reasons` gives the reason per field. An Aurora cluster gives one object per member under `members`.

## 10. Chat: `get_database_health`

Its output gains `slow_statements`, the top 5 from `/fleet/{identifier}/slow-queries?window=1h`, and the `sessions` object (§9.4). The new recommendations arrive through the existing recommendations field. The system prompt gains one line: use it for "what's slow on X" questions, and quote the statement and numbers rather than guessing at causes. Access is unchanged: every role.

## 11. Frontend

- **A new page, "Slow queries"** (🐢), between Approvals and Audit & reports. The panel is too narrow for a fleet list (my call).
  - Window selector (1 h / 24 h / 7 d) and sort selector; filters for env, engine, region and database.
  - "Data as of <time> · window <start>–<end>".
  - A table: database, users, avg time per call, calls/s, rows/call, load share, and the statement's first line in JetBrains Mono. Selecting a row opens an expander with the full text, waits, users and "ran without an index" when present.
  - **Generate report** for the selected database, or for the env filter when no database is selected. The report appears on Audit & reports like the others.
  - Below the table: "No slow-query data for: …" listing `unavailable` instances with their reasons.
- **Panel row expansion** gains a "Slow statements (last hour)" section: the top 3, each with time per call, calls and the first line of text, and a link to the Slow queries page filtered to that database.
- **Panel row expansion** also gains a one-line "Sessions" summary from `sessions` (§9.4), for example "Blocked 0 · idle in transaction 0 (longest 0 s) · idle 62%". Unknown values show "n/a" with the reason on hover. The new recommendations use the existing cards.
- Visible to every role (my call: it's read-only, like the panel).
- Colour is never the only signal (part 1 §8.2): slow rows carry `⚠` / `⛔` with the level word.

## 12. Known limits (stated in the README and on the page's help text)

- **Shortened text.** Long statements show as much tokenized text as PI returns; the rest is not available without reading raw SQL.
- **Session signals are counts, not culprits.** The panel can say 12 sessions are blocked, but not which session blocks them. The recommendation gives the DBA the query to run.
- **Session signals reach the panel at the next poll** (≤ 5 min), not within seconds like CloudWatch alarms.
- **Averages, not single runs.** A statement that is usually fast but sometimes takes 40 s shows its average.
- **Top 25 by load per window.** On a busy database, a slow but rare statement can rank below the top 25 and be missed. Slow-query logs (approach C) would catch it; they are out of scope.
- **Engine support.** Per-statement stats need `pg_stat_statements` (Postgres) or `performance_schema` (MySQL) and a PI-supported engine version and class.
- **Performance Insights has moved into CloudWatch Database Insights.** The PI console reached end of life in 2026, and PI users moved to Database Insights Standard; the PI API this part uses is still served. The builder confirms that against current AWS documentation before starting.

## 13. Testing

- PI responses come from recorded fixtures for each engine family (Postgres and MySQL), including a response with no stats and a `NotAuthorizedException`. No AWS in CI, as in parts 2–4.
- Window maths: non-overlapping windows, the first-poll case, a gap longer than an hour, and aggregation across samples (§7.2).
- An anti-goal test: no code path requests the `db.sql` dimension (untokenized SQL) or calls `GetDimensionKeyDetails`, and the IAM policy grants exactly `pi:GetResourceMetrics`, `pi:DescribeDimensionKeys` and `pi:ListAvailableResourceMetrics`.
- The cluster report merges members by tokenized text and lists the instances.
- The slow-query check: thresholds, `min_calls_per_hour`, `unknown` cases, Aurora worst member.
- Session checks with fixtures for Postgres (counter present, falling back to `blocked_transactions`, counter missing) and MySQL (lock-wait load, `open_transactions` unknown). The median ignores a single-minute spike. A missing counter gives `unknown`, never `ok`.
- The pooler rule: fires with high connections and a high idle share; stays quiet with a low idle share; fires with "unknown" evidence when the idle share is unavailable. Part 4's pooler tests are updated for the new evidence line.
- Contract tests for the new endpoints against both health-analytics and the mock.
- Retention deletes rows older than 7 days and nothing newer.

## 14. Left to the builder

- Module layout inside `services/health_analytics`.
- Where the per-window total load is stored (§7.2).
- The exact PI stat names per engine (§6.4), and the RDS (non-Aurora) counter names (§6.6), verified against AWS documentation.
- How the MySQL lock-wait load is fetched (§6.6): a grouped `GetResourceMetrics` query or the stored per-statement waits, as long as it is per-minute.
- Indexes on the new tables.
- md report wording within §9.3.
- How the Slow queries page's row selection is implemented in Streamlit.

## 15. Out of scope

- Database logins and the checks that still need them: per-table old-row buildup, seq-scan counts, blocker identification, running-transaction age (a later part).
- Transaction age on MySQL.
- Regression detection against a statement's own baseline.
- Slow-query logs and execution plans.
- Alerts, alarms or SNS for slow queries or the session checks.
- Real login.
