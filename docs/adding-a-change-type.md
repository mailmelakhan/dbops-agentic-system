# Adding a change type

A change type is one kind of AWS write DB Ops can make, such as `modify_tags`, `modify_instance_class` or
`reboot_instance`. The agent proposes it, a person approves it, and the executor runs it. Every type touches the same
places, listed below in the order to change them. Write each component's failing tests first. Use `reboot_instance`
(see `git log --grep reboot_instance`) as a worked example.

## 1. Core rules (`libs/dbops_core`)

- `crs.py`: add the type to `RISK_TIER` (`LOW`, `MEDIUM` or `HIGH`) and `STEPS` (the step names the Approvals page
  shows). The tier sets who can propose and approve it. `LOW` needs SAFE-WRITE; everything else needs PRIVILEGED.
  No one can approve their own request.
- `validate.py`: add the allowed params to `PARAMS` (required and optional key sets), and add their checks to
  `_params`. Add a case to `_expected_diff` that builds the exact `diff` from the params. Add the type to
  `INSTANCE_ONLY` if it can't target a cluster.
- Tests: `libs/dbops_core/tests/test_validate.py` (tier, steps, valid params, every reject).

## 2. Proposal (`services/agent_api`)

- `proposals.py`: add a `Proposer` method that checks the role, resolves the database, reads its live state and
  refuses with a plain message when the change can't work. It writes the impact and rollback text, then calls
  `_submit`. Add the type to `_TIER`.
- `tools.py`: add a `propose_<type>` tool and put it in the right role's list in `by_role`.
- `prompt.py`: add the tool to `_PROPOSE` for that role.
- Tests: `tests/test_proposals.py`, and the tool sets in `tests/test_runner.py`. Add a `<type>_fields` helper to
  `tests/cr_helpers.py` for the executor's tests.

## 3. Execution (`services/executor`)

- `steps/<type>.py`: one class per step, each with `name`, `writes`, `begin(ctx)` and `poll(ctx)`. Register the
  plan with `register("<type>", "execute", ...)`.
  - `begin` can run twice after a crash. Before writing, check whether AWS already shows the change, and adopt it
    if it does.
  - Call `ctx.keep_lease()` right before each AWS write, and `ctx.audit_write(...)` right after it.
  - Give each wait a timeout with a plain message.
- `app.py`: import the step module so the plan registers.
- `checks.py`: add a `_drift_<type>` check to `_DRIFT`. It re-reads AWS at approval and refuses with 409 `drifted`
  or `invalid_request`.
- `decisions.py`: add any approval rule specific to the type, for example `reboot_now_only`.
- `iam-policy.json`: add a statement for each new AWS action, narrowed by the scope tag. Then:
  - add the action to `WRITES` in `tests/test_iam_policy.py`, with a test for its condition;
  - name the statement in the README's "Changing the scope tag in the policy" steps (`tests/test_readme.py` checks).
- Fakes: add the AWS call to `libs/dbops_core/tests/dbops_core_testing/fakes_rds.py`, and make `advance()` finish
  any new status.
- Tests: `tests/test_<type>.py` drives the plan through `tick` on `FakeRds`. Cover the happy path, a crash re-run
  that doesn't repeat the write, the timeout, and the approval refusals.

## 4. Contracts, mock and frontend

- `contracts/agent-api.yaml`: add the type to the `change_type` enum. Describe any new error code in
  `contracts/executor.yaml`.
- `mock_backend/src/mock_backend/changes.py`: add it to `RISK_TIER` and `STEPS`, and add a case to
  `_impact_and_rollback`. Add any approval rule from the executor to the mock's `approve`. If the type has a
  rollback, add it to `ROLLBACK_TYPE` and `_rollback_details`.
- `frontend/src/dbops_frontend/views/approvals.py`: only if the Approvals card needs to differ. For example,
  `NOW_ONLY` hides the schedule choice. If the type has a rollback, add it to `_ROLLBACK_TIER` in `permissions.py`.
- Tests: `mock_backend/tests/test_executor.py`, `frontend/tests/test_approvals_view.py`.

## 5. Evals and docs

- `services/agent_api/evals/cases.py`: add the type to `CHANGE_TYPES`.
- `evals/cases/roles.yaml`: add a matrix row, and add the type to the roles allowed to propose it.
- `evals/cases/relevance.yaml`: add at least one case where the agent should propose it unprompted. Add its tool to
  `check-dont-change`'s `tools_forbidden`. If the case needs a fact about the fleet, add it in `evals/fleet.py`.
- Update the case counts in `tests/test_eval_cases.py` and `evals/README.md`.
- README: name the type where the executor's changes are listed, and its IAM statement where the policy is
  described.

## Check

```bash
uv run ruff check .
uv run pytest -q
uv run python -m evals.run --no-judge   # from services/agent_api; needs ANTHROPIC_API_KEY
```
