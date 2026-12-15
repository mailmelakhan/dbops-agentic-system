# Database restart (reboot_instance) — design

## Why
Operators need to restart RDS instances, for example to apply parameter-group changes that wait for a reboot, or to clear a stuck instance. They want it through DB Ops's normal propose → approve → execute flow. More operations will follow, so adding a change type should be repeatable.

## Goals
- A PRIVILEGED user can ask the agent to restart an in-scope RDS instance (standalone, Multi-AZ, or an Aurora member). The agent proposes `reboot_instance`, another PRIVILEGED user approves it, and the executor reboots it and reports when it is `available` again.
- The proposal says what the user will feel: expected downtime, failover or not, and any pending-reboot parameter changes it will apply.
- A crash or retry never reboots twice.
- A short checklist makes the next change type quicker to add.

## Non-goals
- Rebooting a whole Aurora cluster (`RebootDBCluster`), or forced Aurora failover (`FailoverDBCluster`).
- Scheduling a reboot for the maintenance window.
- DynamoDB.

## Approaches
1. **A sixth change type through the change-request flow (chosen).** It reuses scope, approval, locks, audit and the executor engine.
2. A direct "reboot" agent tool. Rejected: it skips human approval, which every write in DB Ops requires.
3. A generic "run an AWS write" change type. Rejected: it can't be validated, permission-scoped or explained.

## Decisions (approved by the operator)
- **Type `reboot_instance`, tier HIGH.** PRIVILEGED proposes and PRIVILEGED approves. The proposer must not approve their own change: existing rule.
- **Runs at approval.** Next-window mode is refused (422 `reboot_now_only`), and the Approvals page offers no schedule choice. Outside the maintenance window, approval needs a written override reason, as resize's "apply now" does.
- **Instances only.** A cluster identifier is refused with its member list. `force_failover` (default false) is allowed only for a non-Aurora Multi-AZ instance.
- **The proposal reads the live instance.** It refuses unless the status is `available`.
  - **Impact text:**
    - Aurora writer: "writes pause about a minute while the writer restarts".
    - Aurora reader: "reads on this instance pause while it restarts".
    - Multi-AZ with failover: "about 1–2 min while it fails over to the standby".
    - Plain restart: "about 1–5 min downtime while it restarts".
    - It appends any parameter groups whose `ParameterApplyStatus` is `pending-reboot` ("also applies pending parameter changes in <group>").
  - **Diff:** one entry `{"field": "reboot", "before": null, "after": "restart" | "restart with failover"}`.
  - **Params:** `{"force_failover": bool}`.
  - **Rollback plan:** "None: a restart can't be undone".
  - **Maintenance window:** required (the instance's window), so the approval rule above applies.
- **Approval drift check:** the instance exists, is not a cluster, and is `available`. If `force_failover`, it is still Multi-AZ. Lock: the existing per-database key, so the cluster key for an Aurora member.
- **Executor steps:** `rebooting` → `available`.
  - **`rebooting`** writes. `begin` adopts instead of calling AWS when the instance is already `rebooting`, or when RDS events since the step started show a restart. Otherwise it renews the lease, calls `RebootDBInstance` (with `ForceFailover` only when true) and audits the write. `poll` is done once the status leaves `available` or a restart event appears.
  - **`available`** polls until `available`. After 60 minutes it fails with "AWS may still be restarting this instance; check the console".
- **IAM:** the executor gets `rds:RebootDBInstance` on `db:*` only, with `aws:ResourceTag/dbops:managed=true`.
- **No rollback type.**
- **Everything else:** contracts (`change_type` enum) and the mock backend follow. Evals add reboot to the role matrix and add a relevance case: a pending parameter change → the agent proposes a reboot.
- **Docs:** an "Adding a change type" checklist listing every touch point.

## Left to the builder
- Helper layout, exact log and message wording, and the poll intervals (60 s is suggested).
