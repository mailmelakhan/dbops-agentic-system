# DB Ops part 3: executor — design

Status: draft for approval · 2026-12-03

Builds on [part 1](2026-11-14-db-ops-frontend-design.md) (architecture, contracts, change rules §4–§7) and
[part 2](2026-11-19-agent-api-design.md) (agent-api, scope, proposals). Where this document says nothing, those
two still hold.

## 1. Intent

Part 3 makes approved changes happen for real. A new `executor` service, the only component holding AWS write
credentials, carries out approved change requests (CRs) against the RDS and Aurora databases in scope: tag
changes, snapshots, restore tests and instance-class resizes, plus the snapshot-delete rollback.

**Framing (decided by user): a real product, not a prototype.** All four change types run against AWS. Design choices
favour correctness, recoverability and auditability over polish.

At the same time, CRs, audit and reports move out of the in-memory mock into Postgres, so they survive restarts
and both services share one record. After part 3, the mock serves only the fleet panel (until part 4).

## 2. Decisions taken in conversation

| Topic | Decision | By |
|---|---|---|
| Scope of execution | All four change types (and the snapshot-delete rollback) execute against AWS | user |
| IAM | Widen part 1's write list for Aurora and rollback; every write action narrowed by tag (§11) | user (accepted proposal) |
| Scheduled changes | A watcher polls AWS for scheduled resizes and cancellations and survives restarts | user (accepted proposal) |
| Local Postgres port | The uncommitted `docker-compose.yml` change (published port, `./pgdata` bind mount) stays local and is not committed | user (accepted proposal) |
| Restart safety | Every step is recorded before and after it runs; every created resource has a predictable name and is tagged with its CR; on restart the executor resumes by checking AWS, never by repeating a step blindly | user (accepted proposal) |
| Concurrency | One change at a time per database; a second approval returns a clear "busy" error | user (accepted proposal) |
| Drift | Checked at approval and again immediately before the first write | user (accepted proposal) |
| Watcher | One background loop handles every wait on AWS | user (accepted proposal) |
| Data | CRs, audit and reports move to Postgres; agent-api writes pending CRs and chat audit; executor writes every transition after `pending`; "Execution is simulated" banner removed | user (accepted proposal) |
| Login | Keep header identity + shared service token + `users.yaml` for part 3; real login is its own later part | user (option A) |
| Execution engine | Own step runner on Postgres (option A, §4) | user |
| Aurora member in scope, member or cluster not tagged | **Changes to a member require the member AND its cluster to carry the scope tag** (options C + A). A member tagged on its own, or reached only through a tagged cluster, stays visible to chat (part 2 read scope), but any change to the member is refused with a message telling the user to tag both (§7.3, §9, §11) | user (options C and A) |
| Real-AWS checks | Run as throwaway spikes with the `default` profile at the start of the build (§13) | user |
| Customer-managed KMS keys | A narrow KMS permission, usable only through RDS, so restore tests work on CMK-encrypted sources (§11) | my call: proposed, not explicitly answered |

## 3. Goals, non-goals, anti-goals

**Goals**
- Approving a CR on the Approvals page carries it out in AWS and shows real progress, step by step.
- A crash or restart of the executor at any moment never loses a change, never repeats a write blindly, and never
  leaves a temporary restore-test resource running unnoticed.
- Every write the system makes to AWS is attributable: to a CR, to an approver, and to an audit row.
- The executor refuses anything it cannot verify against AWS at the moment it acts.

**Non-goals (this part)**
- Real login (OIDC/Cognito): a later part.
- Real fleet health (part 4). The fleet panel keeps showing mock data.
- New change types, multi-account support, notifications (email/Slack), an approval quorum.

**Anti-goals: failure even if it "works"**
- Any AWS write that did not come from an approved CR, or that touches a database outside the scope tag.
- A temporary restore-test database left running without the CR showing it in red.
- The executor acting on values from the CR row (written by a service that runs an LLM) without re-checking them
  against AWS and against a fixed shape.
- Approving on a database whose state has moved since the request was made.

## 4. Approaches

### 4.1 Execution engine (decided: A)

| | Approach | Trade-off | Outcome |
|---|---|---|---|
| **A** | **Own step runner on Postgres.** Approved CRs become job rows. A worker loop in the executor claims due jobs (`FOR UPDATE SKIP LOCKED` with an expiring lease), runs the next step, records the outcome and when to check again. The watcher uses the same loop. | We write and test the recovery logic. But there are at most four steps per type, every wait is "check AWS later", and it uses agent-api's stack with no new service. | **Chosen** |
| B | A durable-workflow library that checkpoints in Postgres (for example DBOS) | Less recovery code, but a new dependency with its own tables and its own model of a workflow. Production debugging happens inside someone else's engine. | Rejected |
| C | AWS Step Functions with a Lambda per step | AWS provides durable waits and a console view, but execution leaves the container, needs IaC to deploy, is awkward to run under compose, and status must be synced back to Postgres. | Rejected |

Temporal was dropped early because it needs its own server cluster.

### 4.2 Login (decided: A)

| | Approach | Outcome |
|---|---|---|
| **A** | Keep part 1's header identity for part 3; replace it in its own later part. Only the frontend is reachable from outside, in compose and on ECS. | **Chosen** |
| B | Real sign-in (OIDC/Cognito, signed tokens checked by every service) inside part 3 | Rejected for now: roughly doubles the part and touches every service |

## 5. Architecture after part 3

```
browser ─▶ frontend ──AGENT_API_URL──▶ agent-api ──┐
                   ├──EXECUTOR_URL───▶ executor ───┼──▶ postgres  (conversations, runs, CRs, jobs, audit, reports)
                   └──HEALTH_URL─────▶ mock-backend │   (fleet only, until part 4)
   agent-api: read-only AWS principal   executor: write principal (§11)
```

- `migrate` (new, one-shot compose service) runs the schema migrations (§6.1). agent-api and executor start after it.
- `executor` (new): FastAPI app (the contract in `contracts/executor.yaml`), plus the worker loop (§7) in the
  same process, on background threads.
- `agent-api`: the pass-through to the mock is removed. CR reads, rollback, audit and reports are served from
  Postgres (§9).
- `mock-backend`: still the fleet source in compose, and still the full test double the frontend's tests run
  against. The `/internal/*` endpoints from part 2 are removed.
- `frontend`: `EXECUTOR_URL` points at the executor. The `EXECUTOR_SIMULATED` flag and banner are removed. Error
  messages are added for the new codes (§8.5).

**Shared code (my call).** A new workspace package, `libs/dbops_core`. agent-api and executor both depend on it,
and it holds:
- the table definitions and Alembic migrations;
- `users.yaml` identity loading;
- the scope resolver;
- `window_state`;
- the CR-shape validators;
- the audit writer.

agent-api's existing `scope.py`, `identity.py` and the window helper move there unchanged, and agent-api imports
them. Each service owns its own routes and AWS logic.

## 6. Data

### 6.1 Schema ownership and migrations (my call)

- Two services now write shared tables, so `metadata.create_all` is replaced by Alembic migrations in
  `libs/dbops_core`.
- The `migrate` service runs `alembic upgrade head` and exits. agent-api and executor depend on it through
  `service_completed_successfully`.
- The first migration must work on a database that part 2's `create_all` already populated. Create the part-2
  tables only if they are absent, then add the new ones.
- Services never create tables themselves. Tests build the schema through the same migrations, on sqlite and on
  Postgres.

### 6.2 Tables

Columns are listed by meaning; types and indexes are left to the builder unless stated.

**`change_requests`.** The contract's `ChangeRequest` fields, plus:
- `id`: `CR-0001`, …, from a Postgres sequence (sqlite: max+1 inside the insert transaction).
- `database`: jsonb `{identifier, kind, engine, region}`.
- `lock_key`: nullable text (§7.5). A unique index on non-null values enforces one change at a time per database.
- `updated_at`.
- `version`: an integer, bumped on every update, used for optimistic checks.

**`jobs`.** One row per piece of background work: `execute`, `watch_scheduled`, `cancel`, `cleanup_retry`. Each
row holds:
- `cr_id`, `kind`;
- `step` (index into the CR's progress), `step_state` (jsonb: what was started, AWS identifiers, `started_at`,
  the attempt count);
- `next_run_at`, `lease_owner`, `lease_until`;
- `status`: `active | done | failed`;
- `created_at`, `updated_at`.

**`audit`.** The contract's `AuditRow`:
- `id`: `aud-` plus a sequence;
- `ts`, `user`, `action`, `tool`, `database`, `result` (`ok | error | denied`), `change_request_id`, `detail`.

Index on `ts` and on `(user, database, tool)`. The cursor is opaque: it encodes `(ts, id)` of the last row (keyset
paging, my call; the mock used offsets).

**`reports`** holds `id`, `kind`, `title`, `status`, `error`, `created_at`, `created_by` and `formats`.
**`report_files`** holds `report_id`, `format` and `content` (text). Reports are small (markdown and csv), so they
live in Postgres; no object store is needed.

### 6.3 Who writes what

| Writer | Rows |
|---|---|
| agent-api | conversations, runs, events (as today); `change_requests` inserts with status `pending` (chat proposals and rollback CRs); `audit` rows for chat, tool calls, proposals and rollback proposals; change-history `reports` |
| executor | every `change_requests` update after `pending`; `jobs`; `audit` rows for decisions, steps and AWS writes; restore-test `reports` |

Each status change and its audit row are written in **one transaction** (my call). There are no status changes
without an audit trail.

## 7. Execution engine

### 7.1 Worker loop

- Each executor process runs `EXECUTOR_WORKERS` worker threads (default 4).
- A worker claims one due job:

  ```sql
  SELECT … FROM jobs
  WHERE status = 'active'
    AND next_run_at <= now()
    AND (lease_until IS NULL OR lease_until < now())
  FOR UPDATE SKIP LOCKED
  LIMIT 1
  ```

  It sets `lease_owner` and `lease_until = now + 2 min`, runs one **tick** of the job's current step, writes the
  outcome, and releases the lease.
- The lease is renewed if a tick runs long.
- An idle worker sleeps about 2 s.
- If a process dies, its leases expire and another worker (or the same process after restart) picks the jobs up.
- Several executor replicas are safe, but compose runs one.
- On sqlite (unit tests only), claiming is serialised with a process lock.

### 7.2 Step contract

A change type is an ordered list of steps; their names are the CR's `progress` steps (§7.4). Each step implements:

- `begin(ctx)`: performs the step's one AWS write, if it has one. It must be **idempotent**:
  - First look for the resource or effect by its predictable identifier.
  - If it already exists **and carries `dbops:cr=<this CR>`**, adopt it.
  - If it exists without that tag, fail with `name_collision`. Never touch it.
  - The job records `begun: true` and the AWS identifiers in `step_state` in the same transaction that marks the
    step `active`, **before** the call. A crash between that record and the call is resolved by the existence
    check on the next tick.
- `poll(ctx) → done | wait(seconds) | failed(reason)`: reads AWS and decides.

The tick logic:
1. If `begun` is false, run the pre-write checks (§7.3), then `begin`.
2. Otherwise run `poll`.
3. `wait` sets `next_run_at`.
4. `done` marks the progress step `done`, with its time, and advances to the next step.
5. `failed` runs the type's failure path (§7.4).

Steps never sleep inside a tick.

**AWS errors inside a tick:**
- **Transient**: throttling, 5xx, timeouts, connection errors. Retry with backoff (15 s, 30 s, 60 s, … capped at
  10 min). After 8 consecutive transient failures, fail the step.
- **Permanent**: `AccessDenied`, `InvalidParameter*`, `Invalid*State`, `*NotFound` when the resource is expected,
  quota errors. Fail the step. `status_reason` gets a readable message: the AWS error code plus our sentence,
  never a raw dump.

boto3 is configured with `retries={"mode": "adaptive"}` underneath.

### 7.3 Checks before acting

**At approve (synchronous, in the HTTP request), in this order:**
1. identity;
2. CR exists;
3. status `pending`;
4. not the requester (`403 self_approval`);
5. role for the tier (`403 forbidden_role`);
6. **shape validation** of the CR (§7.6);
7. the target is still in scope, from a live AWS read (`409 out_of_scope`). **For an Aurora member instance,
   the member and its cluster must both carry the scope tag** (decided by user). Neither tag alone is enough for
   a change. The message names the instance, the cluster and the tag, for example "prod-aurora-1 and its cluster
   prod-aurora must both be tagged dbops:managed=true before DB Ops can change this instance. Add the tags in AWS,
   then approve again.";
8. the maintenance-window rule, for HIGH changes, using the **live** `PreferredMaintenanceWindow` rather than the
   value stored in the CR (`422 window_override_reason_required`);
9. drift (`409 drifted`);
10. take the database lock (`409 database_busy`);
11. write status, approval, job and audit in one transaction;
12. return `202`.

AWS read failures at approval return `502 aws_unavailable`, and nothing changes.

**Before the first write (in the job).** Scope and drift are checked again. If either fails:
- the CR becomes `failed` with `status_reason`;
- the lock is released;
- nothing is written to AWS.

**Drift rules per type:**
- `modify_tags`: for every key in the diff, the current value equals `before` (unrelated tags may differ).
- `create_snapshot`: the source exists, its status is `available`, and the snapshot identifier does not exist yet.
  An instance that belongs to an Aurora cluster is refused with `409 invalid_request` naming the cluster to
  snapshot instead (final review); the proposal refuses it too.
- `delete_snapshot`: the snapshot exists, is `available`, and carries `dbops:created-by=executor`.
- `restore_test`: the source snapshot exists and is `available`, and was taken from the CR's database (else `409
  invalid_request`, final review); the temporary identifier does not exist. The
  source must also be one the §11 policy can restore from: it carries the scope tag, or it is named `dbops-*` and
  carries `dbops:created-by=executor`. Otherwise approve answers `409 out_of_scope`, telling the user to turn on
  `CopyTagsToSnapshot` or tag the snapshot (fix round 1, Task 13). agent-api's proposal only picks such a source.
- `modify_instance_class`:
  - the current class equals `from_class`;
  - the status is `available`;
  - `PendingModifiedValues` is **empty**, because `ApplyImmediately=true` would also apply any modification
    someone else left pending;
  - `to_class` is orderable for the engine, version and region.

### 7.4 Change types

All resources the executor creates are tagged `dbops:cr=<cr_id>`, `dbops:created-by=executor`, plus
`dbops:restore-test=true` for restore-test resources. Polls run every 30 s unless stated.

**`modify_tags`** (`applying → done`)
- `applying`: `AddTagsToResource` for added or changed keys, then `RemoveTagsFromResource` for removed keys.
- `done`: re-read the tags and confirm the diff's keys now have their `after` values (removed keys absent);
  unrelated tags are reported in `result.message`, not failed (final review: §7.3 wins, "unrelated tags may
  differ").
- The scope tag key may not be added, changed or removed by a CR. Both agent-api's proposal and the executor's
  validation refuse it (my call): it would take the database out of scope mid-change.

**`create_snapshot`** (`creating → available`)
- `CreateDBSnapshot`, or `CreateDBClusterSnapshot` when `snapshot_kind=cluster`, using the CR's identifier.
- **Snapshot names (fix round 1, Task 13).** Every snapshot DB Ops takes is named `dbops-*`: proposals use
  `dbops-<db>-<yyyymmddhhmm>`, and resize uses `dbops-pre-<cr_id>-<yyyymmddhhmm>`. `validate_cr` refuses a
  `create_snapshot` or `delete_snapshot` CR whose identifier lacks the prefix, because the §11 policy reaches no
  other snapshots.
- Poll until `available`.
- Failure statuses fail the step. The step also fails after `SNAPSHOT_TIMEOUT_HOURS` (default 12) with "AWS is
  still creating the snapshot; check the console".
- `result` includes the snapshot ARN.

**`delete_snapshot`** (`deleting → deleted`, the rollback of a snapshot)
- `DeleteDBSnapshot` or `DeleteDBClusterSnapshot`, then poll until it is not found.
- Only snapshots tagged `dbops:created-by=executor` can be deleted, by policy (§11) and by check.

**`restore_test`** (`restoring → available → verified → cleaned_up`)
- **`restoring`.**
  - **Instance:** `RestoreDBInstanceFromDBSnapshot` with:
    - the temporary identifier and the CR's `instance_class`;
    - the **source's** `DBSubnetGroupName` and `VpcSecurityGroupIds`;
    - `PubliclyAccessible=false`, `MultiAZ=false`, `DeletionProtection=false`;
    - the tags.
  - **Cluster:** `RestoreDBClusterFromSnapshot` (engine and engine version from the snapshot, the source's subnet
    group and security groups, the tags), then `CreateDBInstance` (the same identifier in the instance namespace,
    `DBClusterIdentifier`, the class, the tags) once the cluster exists.
- **`available`.** Poll until the instance is `available`. The step fails after `RESTORE_TEST_TIMEOUT_MINUTES`
  (default 60, from part 1) counted from `restoring`'s start.
- **`verified`.**
  - Read `DescribeEvents` for the temporary resources since `restoring` started.
  - Any event in the `failure` or `recovery` categories, or a status other than `available`, means **failed**.
    Otherwise the test **passed**.
  - The outcome is recorded in `step_state` as `test_outcome`.
- **`cleaned_up`.** This step **always runs**, also when an earlier step failed; if nothing was created, it is a
  no-op check.
  - Delete the instance with `SkipFinalSnapshot=true` and `DeleteAutomatedBackups=true`, then the cluster if
    there is one.
  - Poll until both are not found.
  - Failures retry automatically 3 times with backoff (1, 5 and 15 minutes). After that the CR becomes
    `failed_cleanup_pending` (red, as in part 1).
- **Final status:**
  - `succeeded` if the test passed and cleanup finished;
  - `failed` if the test failed and cleanup finished;
  - `failed_cleanup_pending` if cleanup is stuck.
- **Retry cleanup** (PRIVILEGED) re-runs only `cleaned_up`. When it finishes, the status becomes the test's
  outcome. Part 1 said "→ succeeded"; reporting a failed test as succeeded would be wrong (my call).
- **Report.** At the end the executor writes a `restore_test` report in md and csv: source, snapshot, class,
  temporary identifiers, step timings, events read, outcome, cleanup result. It sets `result.report_id`.

**`modify_instance_class`**
- **`mode=now`** (`pre_snapshot → modifying → available`):
  - `pre_snapshot`: a snapshot named `dbops-pre-<cr_id>-<yyyymmddhhmm>` (my call: adding the stamp avoids collisions if
    the CR numbering is ever reset), polled until `available`.
    - For an Aurora member it is a **cluster** snapshot of its cluster. The cluster always carries the scope tag,
      because changes to Aurora members require it (§7.3).
    - If the snapshot fails, the CR fails and nothing was modified.
  - `modifying`: first re-check the maintenance window, because the pre-change snapshot can take hours (my
    call).
    - If the approval was made inside the window and the window has since closed, the CR fails with "the
      maintenance window closed while the pre-change snapshot ran; nothing was modified". The requester can
      propose the change again.
    - An approval made with an override reason is not re-checked.
    - Otherwise call `ModifyDBInstance(DBInstanceClass=to_class, ApplyImmediately=true)`.
  - `available`: poll every 60 s until the status is `available`, the class equals `to_class`, and no class is
    pending. The step fails after `MODIFY_TIMEOUT_HOURS` (default 3) with "AWS may still be applying this change;
    check the console".
- **`mode=next_window`** (`pre_snapshot → scheduled → applied`):
  - The approval returns `202 {status: "scheduled"}`.
  - The job takes the pre-change snapshot immediately, then calls `ModifyDBInstance(…, ApplyImmediately=false)`.
  - **Trade-off, my call:** the snapshot is taken at approval time, not just before the window. AWS gives us no
    hook at window start, and a snapshot taken days earlier is still a valid restore point for the class change,
    which doesn't touch data.
  - The watcher polls every 5 minutes:
    - The class equals `to_class` and nothing is pending: `applied`, then `succeeded`.
    - The pending class disappeared but the class is unchanged: `failed`, with "the pending change was removed
      outside DB Ops".
  - There is no timeout: AWS may defer a window.
- **Cancel** (PRIVILEGED, from `scheduled`):
  - Before the `ModifyDBInstance` call has been made: stop the job and mark the CR `cancelled`.
  - After it: `ModifyDBInstance(DBInstanceClass=from_class, ApplyImmediately=false)`, then poll until
    `PendingModifiedValues` has no `DBInstanceClass`, then `cancelled`.
  - If AWS applied the change before the cancel landed: `succeeded`, with `status_reason` "applied before the
    cancel took effect".
  - **Must be verified on a real account** (§13): it's unconfirmed whether resubmitting the current class clears
    the pending value. If it doesn't, the fallback is a design question to bring back, not to improvise.

### 7.5 One change at a time per database

- **`lock_key`** is `region/kind/identifier` of the CR's database. For an Aurora member instance it is its
  **cluster's** key (my call): cluster snapshots and member resizes are kept apart. It is set on approve and
  cleared when the CR reaches a terminal status.
- **Restore tests don't lock the source.** They read a snapshot and create separate resources.
- **Scheduled resizes** hold the lock `sched/region/kind/identifier` instead. For an Aurora member that is also
  its **cluster's** key (my call). Two members of one cluster therefore never have class changes pending in the
  same window, so a reader and the writer don't restart together. The cost is that a scheduled reader resize
  blocks resizing the writer until it is applied or cancelled.
  - While one is scheduled, tag changes and snapshots may still run.
  - Another resize of the same instance, in either mode, is refused with `database_busy`.
- The unique index on `lock_key` makes the rule hold under concurrent approvals and multiple replicas. A
  resize's approval checks both keys in its transaction.

### 7.6 Distrust of CR contents

CR rows are written by agent-api, which runs an LLM. The executor treats `params`, `diff` and `database` as
untrusted. Before acting it validates them against a fixed schema per type:
- identifiers match RDS naming rules and length limits;
- `temporary_identifier` starts with `restoretest-`;
- `instance_class` matches `db.[a-z0-9]+.[a-z0-9]+`;
- tag keys and values are within AWS limits;
- the region is in `DBOPS_AWS_REGIONS`;
- (final review) `diff` equals the diff agent-api derives from `params` for every type, so the approver approves
  what the executor applies (a restore test's `estimated_cost_per_hour` entry may hold any value);
- (final review) a resize targets `database.kind=instance`; a cluster snapshot's identifier is at most 63
  characters (the proposal truncates `dbops-<cluster>-<stamp>` to fit); `dbops:cr`, `dbops:created-by` and
  `dbops:restore-test` are reserved tag keys a tag change may not set, change or remove.

It re-derives every "before" value from AWS (§7.3). Validation failures return `409 invalid_request`, with the
offending field named, and are audited.

**Related agent-api fix.** `restoretest-<source>-<yyyymmddhhmm>` can exceed RDS's 63-character limit for
instances and clusters. The proposal truncates the source part so the whole identifier fits, and the executor
validation rejects anything longer.

### 7.7 Startup and restart

Nothing special happens at startup: active jobs with expired or absent leases are simply due.
- A CR in `executing` whose job is `done` or `failed` is inconsistent. A startup check reports it in the log and
  in an audit row; it is never silently "fixed".
- The executor's `/healthz` reports whether the worker threads are alive and whether the database is reachable,
  answering 503 when either is not (compose and ECS health checks read the status code).

## 8. Executor API

### 8.1 Endpoints

The endpoints are as in `contracts/executor.yaml`, with these clarifications:
- **`approve`:** §7.3. The `mode` field is ignored for LOW and MEDIUM CRs (always `now`). For HIGH CRs, `now`
  outside the window needs `override_reason`, which is stored in `approval` and in the audit row.
- **`reject`:** same requester and role rules as approve; the `reason` is required.
- **`withdraw`:** requester only, from `pending`.
- **`cancel`:** §7.4.
- **`retry-cleanup`:** §7.4.

### 8.2 Audit actions written by the executor

They keep the mock's names:
- `change.approved`, `change.rejected`, `change.withdrawn`;
- `change.approve_denied`, `change.reject_denied`, `change.withdraw_denied`, `change.cancel_denied`,
  `change.retry_denied`;
- `change.cancel_requested`, `change.cancelled`;
- `change.executed`, `change.failed`;
- `change.cleanup_failed`, `change.cleanup_retry`, `change.cleanup_retried`.

New:
- `change.step`: one row per step finished or failed, with the step name in `detail`;
- `aws.write`: one row per AWS write call, with the operation name in `tool`, the resource identifier, and the
  request ID in `detail`.

Automatic actions use the user `executor`.

### 8.3 Progress

`progress[]` is updated on every step transition. The frontend already reads it through agent-api's
`GET /change-requests/{id}`.

### 8.4 Contract changes (`contracts/executor.yaml`)

- `409`: add `database_busy`, `out_of_scope` and `invalid_request` to the conflict description.
- Add `502 aws_unavailable` on approve and cancel.
- The mock keeps conforming; it never needs to produce the new codes.

### 8.5 Frontend

- Remove `EXECUTOR_SIMULATED` and the banner.
- Add plain-words messages for `database_busy`, `out_of_scope`, `invalid_request` and `aws_unavailable` in
  `format.py`.
- No layout changes.

## 9. agent-api changes

- **Pass-through removed.** `GET /change-requests`, `GET /change-requests/{id}`, `/audit`, `/audit/facets`,
  `/reports*` and `POST /reports/change-history` are served from Postgres with the same contract.
  `POST /change-requests/{id}/rollback` moves here too: it builds the rollback CR (part 1 §6 rules) and reads live
  values with its read-only AWS client, for example the current maintenance window for a resize rollback.
- **Proposals and audit** insert into Postgres directly, instead of calling the mock's `/internal/*` endpoints.
  - The insert gives the CR its `id`, `risk_tier`, `status: pending`, `created_at`, a pending `progress`, and the
    `change.proposed` audit row, in one transaction.
  - If an audit write fails, the run still continues (part 2), but it's now a local database write.
- **Change-history reports** are generated on a background thread from the `audit` table: `generating →
  ready | failed`.
- **Fleet-health report bridge (temporary, my call).** Fleet-health reports are created by health-analytics,
  which is still the mock until part 4.
  - `GET /reports` merges the mock's `fleet_health` reports into the list.
  - `GET /reports/{id}` and `/download` fall through to the mock for ids not found in Postgres.
  - This bridge is removed in part 4, when health-analytics writes its reports to Postgres.
- **The scope tag is protected:** `propose_modify_tags` refuses changes to the scope tag key (§7.4).
- **Aurora members need their own tag and a tagged cluster** (decided by user). Every `propose_*` tool refuses a
  change to an Aurora member instance unless the member and its cluster both carry the scope tag. The refusal
  tells the user, in chat, to tag both, naming the instance, the cluster and the tag, with the executor's
  wording except that it ends "then ask again." (§7.3). Reads are unchanged: a member tagged on its own, or
  reached through a tagged cluster, is still visible to chat.

## 10. Configuration and deployment

**New `executor` environment variables:**

| Variable | Meaning |
|---|---|
| `DATABASE_URL` | the shared Postgres database |
| `DBOPS_SERVICE_TOKEN`, `DBOPS_USERS_FILE` | identity, as everywhere |
| `DBOPS_SCOPE_TAG_KEY`, `DBOPS_SCOPE_TAG_VALUE`, `DBOPS_AWS_REGIONS` | the same values as agent-api |
| `EXECUTOR_WORKERS` | worker threads (default 4) |
| `RESTORE_TEST_TIMEOUT_MINUTES`, `SNAPSHOT_TIMEOUT_HOURS`, `MODIFY_TIMEOUT_HOURS` | step timeouts (§7.4) |
| AWS credentials | `EXECUTOR_AWS_PROFILE` in compose, mapped to the container's `AWS_PROFILE`; on ECS the task role |

**Compose:**
- Adds `migrate` and `executor`.
- The executor mounts `~/.aws` read-only, like agent-api, but uses a **different profile**. Compose refuses to
  start if `EXECUTOR_AWS_PROFILE` is unset or equals `AGENT_API_AWS_PROFILE` (compose passes agent-api's
  `AWS_PROFILE` under that name). The check runs in the executor's startup (my call).
- The frontend's `EXECUTOR_URL` becomes `http://executor:8000`.
- Only the frontend publishes a port, as before.

**ECS:** a separate task definition and task role carrying the executor policy. The README gets an ECS section
like agent-api's.

**Explicit non-commit:** the user's local Postgres port and `./pgdata` change stays out of commits. `pgdata/` is
added to `.gitignore` so it can't be committed by accident (my call).

## 11. IAM: the executor's policy (`services/executor/iam-policy.json`)

**Read actions:**
- `rds:DescribeDBInstances`, `DescribeDBClusters`, `DescribeDBSnapshots`, `DescribeDBClusterSnapshots`;
- `rds:DescribeOrderableDBInstanceOptions`, `rds:DescribeEvents`, `rds:ListTagsForResource`.

**Write actions, each narrowed by condition:**

| Action(s) | Allowed on |
|---|---|
| `ModifyDBInstance`, `AddTagsToResource`, `RemoveTagsFromResource` | db and cluster resources tagged `<scope key>=<scope value>` (`aws:ResourceTag`); tag changes may not touch the scope key (`aws:TagKeys` condition) |
| `CreateDBSnapshot`, `CreateDBClusterSnapshot` | source tagged with the scope tag; the new snapshot must be named `dbops-*` and created with `dbops:created-by=executor` (`aws:RequestTag`) |
| `kms:CreateGrant`, `kms:DescribeKey` | any key, only with `kms:ViaService` like `rds.*.amazonaws.com` (`StringLike`, so every region in `DBOPS_AWS_REGIONS` works) and (for `CreateGrant`) `kms:GrantIsForAWSResource=true`; needed to restore snapshots encrypted with customer-managed keys |
| `DeleteDBSnapshot`, `DeleteDBClusterSnapshot` | snapshots named `dbops-*` and tagged `dbops:created-by=executor` |
| `RestoreDBInstanceFromDBSnapshot`, `RestoreDBClusterFromSnapshot`, `CreateDBInstance` | new resources named `restoretest-*` must carry `dbops:restore-test=true` (`aws:RequestTag`); the source snapshot must carry the scope tag, or be named `dbops-*` and tagged `dbops:created-by=executor`; the subnet group, parameter and option groups as the restore requires |
| `DeleteDBInstance`, `DeleteDBCluster` | `restoretest-*` resources tagged `dbops:restore-test=true` and `dbops:created-by=executor`, never the scope tag |
| `AddTagsToResource` on create | allowed only for the executor's own tag keys, on `dbops-*` snapshots and `restoretest-*` resources not carrying the scope tag. No condition key ties the tag call to the create request, so the bound is by name. The residual risk is a snapshot someone named `dbops-*` by hand (README "Executor IAM notes") |

**Two-layer rule:** the policy is the backstop and the executor's own checks are the first line. A test asserts:
- the policy has no `*` actions;
- every write action has a tag condition;
- apart from the two conditioned KMS actions, no IAM, EC2, KMS or other non-RDS actions appear.

**Aurora member instances.** IAM tag conditions see the instance's own tags, not its cluster's, and no RDS
condition key expresses "the parent cluster carries the scope tag" for an instance action (spike 2, §13 item 5).
**Decision (user, option A, 2026-12-04):** a change to an Aurora member requires the member itself AND its
cluster to carry the scope tag. The policy therefore conditions member writes (`ModifyDBInstance`, tag changes on
the instance) on the member's own `aws:ResourceTag`, and the executor's scope check (§7.3 step 7) enforces the
cluster tag, since IAM cannot. The loosening the condition would otherwise need is not made.

The exact resource ARNs and condition keys must be checked against the AWS Service Authorization Reference for
RDS during the build. Some create actions need permissions on several resource types (snapshot, subnet group, …),
and the condition keys apply per resource type.

## 12. Testing

- **Unit tests** cover every step's `begin` and `poll` and every drift and validation rule. They use botocore
  `Stubber` or a small fake RDS client: no AWS in CI, as in part 2.
- **Engine tests** run the worker against sqlite and, where locking matters, Postgres. They cover:
  - a crash after `begun` was recorded but before the AWS call, and after the call but before the result (both
    resume correctly through adoption);
  - lease expiry, which lets another worker take over;
  - a transient-error retry versus a permanent failure;
  - cleanup always running after a failed restore;
  - cleanup giving up after 3 retries and ending in `failed_cleanup_pending`;
  - a retry leading to the test's own outcome.
- **Concurrency tests** run on Postgres: two approvals racing on one database, so exactly one wins and the other
  gets `database_busy`; and a scheduled resize blocking a second resize but not a tag change.
- **Postgres tests** run in the normal suite whenever `DBOPS_TEST_PG_URL` is set. The README documents the
  throwaway-container command used in part 2.
- **Contract tests** check the executor routes against `contracts/executor.yaml`, and agent-api's new Postgres
  routes against `contracts/agent-api.yaml`.
- **Migration tests** cover a fresh database, and a database created by part 2's `create_all`, upgrading to head.
- **Smoke script** (`scripts/smoke_executor.py`), run by hand against a real account with a small tagged test
  instance and a small tagged Aurora cluster: tags and the tag rollback, a snapshot and its delete rollback, a
  restore test of each kind, a `next_window` resize then a cancel, and a `now` resize. It prints the CR progress
  and the audit rows. It costs a few dollars of instance time; the README says so.

## 13. Verify on a real account before relying on it

These run as **throwaway spikes at the start of the build**, with the AWS CLI `default` profile (decided by
user). The account has no RDS databases today, so each spike creates its own small resources: a db.t4g.micro
Postgres instance and a db.t4g.medium Aurora cluster. They are tagged `dbops:spike=true` and deleted at the end;
the cost is a few dollars. The results are written into this document before the steps that depend on them are
built. **If check 1 fails, the build stops and the cancel design comes back to the user** (my call); there is no
improvised fallback.

1. **Cancel:** does `ModifyDBInstance` with the current class and `ApplyImmediately=false` clear a pending class
   change (§7.4)?
2. **Tag conditions:** the condition keys behave as intended for every write action in §11, especially
   tag-on-create for restores and snapshots.
3. **Aurora:** cluster restore plus `CreateDBInstance` works with the source's subnet group and security groups.
4. **`DescribeEvents`:** the categories used to judge a restore test.

### Results (spikes run 2026-12-03, us-east-1, `scripts/spikes/spike_rds.py`)

1. **Cancel: works (2026-12-03).** `ModifyDBInstance(DBInstanceClass=db.t4g.small, ApplyImmediately=false)` showed
   `PendingModifiedValues={DBInstanceClass: db.t4g.small}`. Resubmitting the current class (`db.t4g.micro`,
   `ApplyImmediately=false`) cleared it: `PendingModifiedValues` was `{}` on the first re-read after the call. The §7.4
   cancel design stands.
2. **Tag conditions (2026-12-03):** simulated with `iam simulate-custom-policy` only (no IAM resources created), draft
   statements in `spike_rds.py`. All 16 cases behaved as intended: `ModifyDBInstance` allowed with
   `aws:ResourceTag/dbops:managed=true`, denied untagged or `=false`; `DeleteDBInstance`/`DeleteDBCluster` denied without
   `dbops:restore-test`; `AddTagsToResource`/`RemoveTagsFromResource` on the scope tag denied via
   `ForAllValues:StringNotEquals aws:TagKeys`; restore allowed only with `aws:RequestTag/dbops:restore-test=true`;
   snapshot create allowed on a tagged source and only for a target with `aws:RequestTag/dbops:created-by=executor`;
   snapshot delete only with `aws:ResourceTag/dbops:created-by=executor`. The simulator does not model real RDS
   authorization, so this is necessary, not sufficient. Re-check with a real restricted principal when possible.
   **The draft in `spike_rds.py` is illustrative, not a policy to copy.** The 16 cases did not exercise the
   following gaps; they are requirements for Task 13's real policy (all untested):
   - `AddTagsToResource` on `db`/`cluster` is allowed in the draft's `RestoreCreate` statement with only
     `aws:RequestTag/dbops:restore-test=true` and no `aws:ResourceTag` condition. A principal could then add
     `dbops:restore-test=true` to an in-scope (`dbops:managed`) instance, making it deletable under the delete
     statement, and the same call could carry `dbops:managed` in `aws:TagKeys`, bypassing the scope-tag guard. No case
     combined `aws:RequestTag` with `aws:TagKeys` on `AddTagsToResource`. Requirement: tag-on-create is allowed only
     in the same request as the create (e.g. a condition on `rds:TagsFromRequest`, or the create action carrying the
     tags without a standalone `AddTagsToResource` grant on existing resources), the scope tag key is never settable
     by it, and a test asserts both.
   - `RestoreReadSources` is unconditioned on `snapshot:*`, `cluster-snapshot:*`, `subgrp:*` and `secgrp:*`, so any
     snapshot in the account could be restored. Requirement: limit restore sources to snapshots of in-scope
     databases or snapshots tagged `dbops:created-by=executor` (`aws:ResourceTag` or `rds:snapshot-tag`/
     `rds:cluster-snapshot-tag` on the snapshot resource types), or record why that cannot be expressed.
3. **Aurora restore: works with the planned parameters (2026-12-03).** `RestoreDBInstanceFromDBSnapshot` with the
   source's subnet group and security groups, `PubliclyAccessible=false` and tags went `available`.
   `RestoreDBClusterFromSnapshot(Engine=aurora-postgresql, DBSubnetGroupName, VpcSecurityGroupIds, Tags)` then
   `CreateDBInstance(DBInstanceIdentifier=<cluster id>, DBClusterIdentifier=<cluster id>, Engine=aurora-postgresql,
   DBInstanceClass=db.t4g.medium, PubliclyAccessible=false, Tags)` went `available`. Notes for Task 11:
   - the cluster restore needs `Engine` (required), and `DBSubnetGroupName` is a name string
     (`DescribeDBClusters.DBSubnetGroup`) while the instance's is `DBSubnetGroup.DBSubnetGroupName`;
   - the cluster restore does not restore the member: the instance class must be supplied from the source member;
   - the restored resources carried only the tags passed in the request: the snapshot's own tags
     (`dbops:managed`) were not inherited, so the restore must pass its tags explicitly;
   - nothing beyond the plan was required. Wall time: instance restore about 6 min, Aurora cluster plus member about
     4 min (the cluster went `available` before the member was created).
4. **`DescribeEvents` categories (2026-12-03; event times are UTC):** on a successful restore the instance shows
   `restoration` ("Restored from snapshot ..."), `availability` ("DB instance restarted"), `backup`; the Aurora member
   shows `creation` ("DB instance created") and `availability`; the Aurora cluster shows `creation` ("DB cluster
   created from snapshot ..."). Some events have an empty category list (the `max_wal_senders` adjustment) and
   `notification` appeared ("Cluster topology is updated"). Do not require a particular success event: a restored
   instance shows `restoration`, not `creation`, and judge success by the status becoming `available`.
   **Failure set (unverified: no failure was provoked, so none appeared):** `failure`. The RDS event categories page
   (https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_Events.Messages.html) defines a `failure` category
   for both DB instance and DB cluster sources (e.g. RDS-EVENT-0354/0355, cluster cannot be created). `recovery` is
   not treated as a failure category (it relates to point-in-time recovery; not confirmed on the cited page), and
   `failover` is Multi-AZ/Aurora failover.
   Task 12 treats a `failure`-category event as a failed restore and everything else as informational.
5. **Parent-cluster tag condition: none exists for member instances (2026-12-03). Decided by the user: option A
   (2026-12-04, §11).** The Service Authorization Reference for Amazon RDS lists, for `ModifyDBInstance`, resource type `db`
   only, with keys `aws:ResourceTag/${TagKey}`, `rds:db-tag/${TagKey}` and instance attributes (`rds:DatabaseClass`,
   `rds:DatabaseEngine`, ...). The `rds:cluster-tag/${TagKey}` key exists but is attached to the `cluster` resource
   type (e.g. `AddTagsToResource`/`RemoveTagsFromResource` on a cluster ARN), not to `ModifyDBInstance` on a member.
   Nothing in the reference expresses "the parent cluster carries tag X" for an instance action (read from the
   documentation; not tested against a restricted principal). Decision: Aurora members must carry the scope tag
   too, alongside their cluster (§11).

## 14. Left to the builder

- Table column types, indexes beyond those named here, module layout inside `services/executor`.
- Exact backoff numbers within the stated bounds, and the polling intervals.
- How the worker threads and the FastAPI app share one process.
- Readable sentences for each AWS error code shown in `status_reason`.

## 15. Out of scope

- Real login (a later part).
- health-analytics and the fleet panel (part 4); the fleet-report bridge (§9) is removed there.
- Notifications, approval quorums, new change types, multi-account.
