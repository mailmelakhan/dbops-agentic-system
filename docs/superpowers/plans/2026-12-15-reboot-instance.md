# reboot_instance Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** a sixth change type, `reboot_instance`, from the agent's proposal through approval and execution.
**Architecture:** registered like `modify_instance_class` in each layer (core tables and validation, Proposer and tool, executor drift check, decision rule and step plan, contracts, mock, frontend, evals).
**Tech Stack:** Python, SQLAlchemy, FastAPI, Strands, boto3, Streamlit; tests use FakeRds.
**Spec:** `docs/superpowers/specs/2026-12-15-reboot-instance-design.md`

## Global Constraints
- Type `reboot_instance`, tier HIGH, steps `["rebooting", "available"]`, params `{"force_failover": bool}`.
- Diff: exactly `[{"field": "reboot", "before": None, "after": "restart" | "restart with failover"}]`.
- 422 `reboot_now_only` for next_window. IAM `rds:RebootDBInstance` on `arn:aws:rds:*:*:db:*`, tagged `dbops:managed=true`.

## Review Focus
- **A crash between `RebootDBInstance` and the commit:** the re-run adopts and never reboots twice. Test both adoption paths: status `rebooting`, and a restart event since `started_at`.
- **The first poll sees `available` before AWS flips to `rebooting`:** it must not finish early.
- **`force_failover` on an Aurora member or a Single-AZ instance:** refused at proposal and at approval.
- **A next-window approval of a reboot:** 422, nothing enqueued.
- **READ or SAFE-WRITE asks for a restart:** a role refusal, no change request created.

### Task 1: core (dbops_core)
- **Files:** `crs.py` (RISK_TIER and STEPS), `validate.py` (PARAMS, a `force_failover` bool check, instance-only, the expected diff).
- **Test:** `libs/dbops_core/tests/test_validate.py`. A valid CR passes. These are rejected:
  - a cluster;
  - a non-bool `force_failover`;
  - a diff that doesn't match params;
  - a wrong tier.

### Task 2: agent (proposals, tools, prompt)
- `Proposer.reboot_instance(caller, conversation_id, identifier, force_failover=False) -> dict`
- The `propose_reboot_instance(identifier, force_failover=False)` tool.
- `_PROPOSE[PRIVILEGED]` and `_TIER`.
- **Test:** `services/agent_api/tests/test_proposals.py`, one test per impact text, plus:
  - pending-reboot parameter text;
  - refusals: cluster (lists its members), not available, `force_failover` on Single-AZ or Aurora, READ and SAFE-WRITE roles;
  - the CR passes `validate_cr`.

### Task 3: executor
- `checks._drift_reboot`, the `decisions` 422 `reboot_now_only` rule, `steps/reboot.py` (registered), and `iam-policy.json`.
- Teach FakeRds `reboot_db_instance`: status `rebooting`, then `available` on `advance`. Record the call and add an RDS event.
- **Test:** `services/executor/tests/test_reboot.py` covers:
  - the happy path;
  - adoption on `rebooting`;
  - adoption on an event;
  - an early `available` poll doesn't finish;
  - the 60-min timeout;
  - `ForceFailover` passed only when true;
  - drift refusals;
  - the next-window 422;
  - the audit row.
- Also update the IAM contract tests.

### Task 4: contracts, mock backend, frontend
- The agent-api enum, and the mock's RISK_TIER, STEPS and impact.
- The Approvals page shows the window and override reason but no schedule radio for `reboot_instance`.
- **Tests:** mock and frontend (`test_approvals_view.py`).

### Task 5: evals and docs
- Add the type to evals `CHANGE_TYPES`.
- Add a matrix row to `roles.yaml` (privileged allowed).
- Add a relevance case: billing-db has a pending-reboot parameter group → the agent proposes a reboot of billing-db.
- Fleet: billing-db's parameter group becomes `pending-reboot`.
- Docs: `docs/adding-a-change-type.md`, linked from the README, and a README mention of restarts.
- **Tests:** eval tests, and the README test.

Each task: write the failing tests first, implement, run that component's tests and ruff, and commit. Finally, run the full suite and a whole-branch review.
