# DB Ops

An agentic assistant for operating AWS RDS and Aurora databases. DBAs ask questions in chat, see fleet health at a
glance, and make a small set of AWS-level changes through an explicit approval step.

This repository holds **parts 1-3 of 4** (design specs: [part 1](docs/superpowers/specs/2026-11-14-db-ops-frontend-design.md),
[part 2](docs/superpowers/specs/2026-11-19-agent-api-design.md), [part 3](docs/superpowers/specs/2026-12-03-executor-design.md)):

| Path | What it is |
|---|---|
| `contracts/` | OpenAPI 3.1 contracts for `agent-api`, `executor` and `health-analytics` |
| `config/users.yaml` | The hardcoded test users (bcrypt hashes) |
| `mock_backend/` | A FastAPI mock that implements all three contracts in memory |
| `frontend/` | The Streamlit app: Chat, Approvals, Audit & reports, with a fleet health panel on every page |
| `services/agent_api/` | Part 2: the chat agent (read-only AWS), change-request reads, audit and reports |
| `services/executor/` | Part 3: approves, rejects and runs change requests against AWS (the only write principal) |
| `libs/dbops_core/` | Shared schema and migrations, identity, scope, validation and audit code |

`health-analytics` comes in part 4; until then the mock backend still serves the fleet panel and fleet-health
reports.

## Run it with Docker Compose

```bash
cp .env.example .env        # then set DBOPS_SERVICE_TOKEN to a secret of your own
docker compose up --build
```

Alternatively pass environment variables explicitly. following example uses gemini model and token, currently deepseek is default, pass `DEEPSEEK_API_KEY` to use that.

```bash
AWS_PROFILE=default EXECUTOR_AWS_PROFILE=dbops-executor DBOPS_SERVICE_TOKEN=secret-token-value LLM_MODEL=gemini/gemini-3.1-flash-lite GEMINI_API_KEY=<your-api-key> docker compose up --build
```

Open http://127.0.0.1:8501. Only the frontend publishes a port, and only on localhost.

## Run it without Docker

```bash
uv sync
# terminal 1: the mock backend
cd mock_backend && DBOPS_USERS_FILE=../config/users.yaml DBOPS_SERVICE_TOKEN=dev \
  uv run uvicorn mock_backend.app:build_from_env --factory --port 8000
# terminal 2: the frontend
cd frontend && DBOPS_USERS_FILE=../config/users.yaml DBOPS_SERVICE_TOKEN=dev \
  AGENT_API_URL=http://localhost:8000 EXECUTOR_URL=http://localhost:8000 HEALTH_URL=http://localhost:8000 \
  uv run streamlit run app.py
```

## Agent Api

`agent-api` runs the chat agent (DeepSeek by default, through the Strands SDK and LiteLLM) against your real AWS account, read-only, and
keeps conversations, change requests, audit and reports in Postgres. Approving a change goes to the executor
(Part 3 below), which **does** change AWS.

1. **Tag the databases the agent may see** with `dbops:managed=true` (key and value are `DBOPS_SCOPE_TAG_KEY` and
   `DBOPS_SCOPE_TAG_VALUE`). Untagged databases are invisible to the agent. A tagged Aurora cluster brings in its members.
2. **Create a dedicated read-only principal** (IAM user or role) and attach
   [`services/agent_api/iam-policy.json`](services/agent_api/iam-policy.json) to it: `rds:Describe*`,
   `rds:ListTagsForResource` and four read-only CloudWatch actions, no write actions at all. Put its credentials in a
   profile in `~/.aws` and set `AWS_PROFILE` in `.env`. The directory is mounted read-only into the container.
3. **Data leaves your machine.** Chat messages and the AWS results the agent reads (database names, status, metrics,
   tags) are sent to the LLM provider (DeepSeek by default). Only tag databases you are happy to show it.
4. Copy `.env.example` to `.env`, set `DEEPSEEK_API_KEY`, `AWS_PROFILE` and `DBOPS_SERVICE_TOKEN`, then:

   ```bash
   docker compose up --build
   ```

   The frontend is at http://localhost:8501; agent-api is only reachable inside the compose network.

   **Switching the LLM:** set `LLM_MODEL` to any [LiteLLM model string](https://docs.litellm.ai/docs/providers)
   (`anthropic/...`, `openai/...`, `bedrock/...`, ...) and that provider's key variable (`ANTHROPIC_API_KEY`,
   `OPENAI_API_KEY`, ...), or `LLM_API_KEY` for any provider. `LLM_API_BASE` points at a custom endpoint. agent-api
   refuses to start when the key is missing. Bedrock uses `AWS_PROFILE`, whose principal then also needs
   `bedrock:InvokeModel`. The model must support tool calling; re-run the smoke script after switching.
5. **AWS MCP server mode** (`AWS_MCP_MODE`):
   - `self-hosted` (default, the verified path): runs `awslabs.aws-api-mcp-server@1.6.1` with `READ_OPERATIONS_ONLY=true`
     and `AWS_REGION` set to the first entry of `DBOPS_AWS_REGIONS`.
   - `managed`: the AWS MCP Server at `AWS_MCP_ENDPOINT` through `mcp-proxy-for-aws-cli@2.0.0` (SigV4 with the same
     profile). Its tool-result shape has not been verified against a real account, and the extra IAM action it
     needs to be invoked is **not** in `iam-policy.json` because it could not be confirmed from the AWS docs: check
     the "AWS MCP Server" IAM page, add that action yourself, and run the smoke script before relying on it.
   The command guard and result filter are the same in both modes. Both servers are pre-installed in the agent-api
   image (`uv tool install`), so nothing is downloaded at run time; the container still needs internet access to
   reach AWS and DeepSeek. Every AWS command is sent with an explicit `--region` (the first entry of
   `DBOPS_AWS_REGIONS` unless the command names one).
6. **Smoke script.** With the stack up, run it once against your real account:

   ```bash
   docker compose exec agent-api python /app/scripts/smoke_agent_api.py --base-url http://localhost:8000 \
     --user lakhan --question "List my databases" --propose-snapshot my-tagged-db
   ```

   It prints the run's events and exits non-zero if the run fails. It is not part of the test suite.
7. The **fleet panel is still mock data** until part 4 (health-analytics); only Chat and the change-request
   proposals come from agent-api.

### Running agent-api on ECS (or EKS)

- **Credentials:** attach `services/agent_api/iam-policy.json` to the **task role** and do **not** set
  `AWS_PROFILE` (a profile missing from the container makes boto3 fail instead of using the role). The task role
  reaches both agent-api and the MCP server process it starts. Avoid relying on an EC2 instance profile: it is the
  host's role, shared by every task on that host. On EKS, use IRSA or Pod Identity the same way.
- **Proxy:** if `HTTPS_PROXY` is set, add `169.254.170.2,169.254.170.23` to `NO_PROXY` so the container credentials
  endpoint isn't sent through the proxy.
- **Secrets:** inject `DEEPSEEK_API_KEY` (or your provider's key) and `DBOPS_SERVICE_TOKEN` from Secrets Manager or
  SSM Parameter Store, not as plain environment values.
- **Everything compose provided:** a managed Postgres for `DATABASE_URL`; `users.yaml` and `prices.yaml` baked into
  the image or mounted, at `DBOPS_USERS_FILE` / `DBOPS_PRICES_FILE`; service discovery (or Service Connect) names for
  `MOCK_BACKEND_URL` and the frontend's `AGENT_API_URL`.

Postgres tests are skipped unless you point them at a database:
`DBOPS_TEST_PG_URL=postgresql+psycopg://user:pw@host/db uv run pytest services/agent_api/tests/test_store_postgres.py`.

## Part 3: executor

`executor` is the only service with AWS write permissions. It approves, rejects, withdraws and cancels change
requests (`contracts/executor.yaml`) and runs approved ones on worker threads: tag changes, snapshots, restore tests
and instance resizes, each with its own checks before it acts and its progress shown on the Approvals page. The
one-shot `migrate` service brings the shared Postgres schema to head before agent-api and the executor start.

1. **A second AWS principal.** The executor must not use agent-api's read-only principal. Create a separate IAM user
   or role (for example `dbops-executor`) and attach
   [`services/executor/iam-policy.json`](services/executor/iam-policy.json) to it, for example as an inline policy:

   ```bash
   aws iam put-user-policy --user-name dbops-executor --policy-name dbops-executor \
     --policy-document file://services/executor/iam-policy.json
   ```

   Put its credentials in a second profile in `~/.aws` and set `EXECUTOR_AWS_PROFILE` in `.env`. Compose maps it to
   the executor container's `AWS_PROFILE`; `~/.aws` is mounted read-only. The executor refuses to start if
   `EXECUTOR_AWS_PROFILE` is unset or equals agent-api's `AWS_PROFILE`.

   **SSO profiles:** an IAM Identity Center (SSO) profile refreshes its token by writing to `~/.aws/sso/cache`,
   which the read-only mount forbids, so the executor fails once the cached token expires. Use access keys for the
   executor's profile, or mount `~/.aws/sso/cache` read-write in addition (and run `aws sso login --profile
   <executor profile>` on the host when it expires).

   **`aws login` profiles** (a `login_session` entry in `~/.aws/config`) are supported: both images include
   `botocore[crt]`, which this credential provider needs, and compose mounts `~/.aws/login` read-write so the
   session's token cache can refresh. When the session itself expires, run `aws login --profile <executor profile>`
   on the host. If the executor can't load its credentials, Approvals says so (`aws_credentials`) and the executor
   log names the exact error.
2. **What the policy allows** (every write is narrowed by tags; the executor's own checks are the first line, the
   policy is the backstop):
   - resizes, and tag changes on databases carrying the scope tag (`aws:ResourceTag/dbops:managed=true`). Tag changes
     can never add or remove the scope tag, `dbops:restore-test` or `dbops:created-by`;
   - snapshots of in-scope databases, named `dbops-*` and created with `dbops:created-by=executor`; deletes only of
     `dbops-*` snapshots carrying that tag. DB Ops names every snapshot it takes `dbops-<database>-<stamp>` (or
     `dbops-pre-<cr>-<stamp>` before a resize), and the executor refuses snapshot CRs with any other name;
   - restore tests: new resources named `restoretest-*` and created with `dbops:restore-test=true`; restored only
     from snapshots carrying the scope tag, or from `dbops-*` snapshots carrying `dbops:created-by=executor`;
     deleted only when they carry `dbops:restore-test=true` and `dbops:created-by=executor` and not the scope tag;
   - `kms:CreateGrant` (for AWS resources only) and `kms:DescribeKey`, only through RDS in any region
     (`kms:ViaService` like `rds.*.amazonaws.com`), for restoring snapshots encrypted with a customer-managed key.
3. **Tagging rules that follow from it.**
   - An **Aurora member** instance can only be resized or retagged if the member itself **and** its cluster carry
     the scope tag (IAM sees only the instance's own tags). The executor and agent-api both say so when a tag is
     missing.
   - A **restore test** of an existing snapshot needs that snapshot to carry the scope tag. Turn on
     `CopyTagsToSnapshot` on the database (automated and manual snapshots then carry its tags), or restore from a
     snapshot DB Ops took. agent-api only proposes such sources (the latest one that qualifies) and refuses a named
     snapshot that doesn't, and the executor refuses to approve one with `out_of_scope`; both say how to fix it.
     The spike script (`scripts/spikes/spike_rds.py up`) creates its databases with `CopyTagsToSnapshot` on.
4. **Changing the scope tag in the policy.** The policy hard-codes the default scope tag `dbops:managed=true`. If you
   set a different `DBOPS_SCOPE_TAG_KEY`/`DBOPS_SCOPE_TAG_VALUE`:
   - **Key:** replace every `dbops:managed` (each `aws:ResourceTag/dbops:managed` condition key, and the entry in the
     `aws:TagKeys` list of `ChangeTagsOnInScopeDatabases`), for example
     `sed -e 's#dbops:managed#myteam:managed#g' services/executor/iam-policy.json > executor-policy.json`.
   - **Value:** change the `"true"` to your scope value in exactly the four `StringEquals` scope conditions, in
     statements `ResizeInScopeInstances`, `ChangeTagsOnInScopeDatabases`, `SnapshotInScopeSources` and
     `RestoreFromInScopeSnapshots`.
   - **Do not change** the three `"Null": { "aws:ResourceTag/<scope key>": "true" }` values, in
     `TagOnCreateExecutorSnapshots`, `TagOnCreateRestoreTestTargets` and `DeleteRestoreTestResources`. There
     `"true"` means "the tag is absent", not the scope value.

   > **Warning:** replacing every `"true"` with your value breaks the policy. The `Null` guards would then let
   > tag-on-create and restore-test deletes reach in-scope databases, or block them altogether, and the
   > `dbops:restore-test` and `GrantIsForAWSResource` conditions would stop matching.

   Regions need no edit: the KMS statements match `rds.*.amazonaws.com`.
5. **Local Postgres data.** If you bind-mount Postgres data to `./pgdata`, that directory is in `.gitignore`.
6. **Smoke script.** It changes real databases, so it is run by hand, never in CI. It needs a small instance and a
   small Aurora cluster, both tagged with the scope tag (members too). With the stack up:

   ```bash
   docker compose exec agent-api python /app/scripts/smoke_executor.py \
     --base-url http://localhost:8000 --executor-url http://executor:8000 \
     --user ankit --approver lakhan --instance my-tagged-db --cluster my-tagged-aurora
   ```

   It proposes each change through an agent-api run (add `--direct` to skip the LLM and insert the CRs directly),
   approves it as `--approver`, prints the progress and audit rows, and exits non-zero on any unexpected status.
   It covers a tag change and its rollback, a snapshot and its delete, a restore test of each kind, a
   `next_window` resize then cancel, and a `now` resize and its rollback (`--only <scenario>` runs a subset).
   **Cost:** two restored copies for up to an hour each, and a resize of the instance: a few dollars of instance
   time. The resize restarts the instance.
7. **Audit.** The executor writes these audit actions (user `executor` for automatic ones): `change.approved`,
   `change.rejected`, `change.withdrawn`, `change.approve_denied`, `change.reject_denied`,
   `change.withdraw_denied`, `change.cancel_denied`, `change.retry_denied`, `change.approve_invalid`,
   `change.cancel_requested`, `change.cancelled`, `change.executed`, `change.failed`, `change.step` (one per step,
   step name in the detail), `aws.write` (one per AWS write call: operation, resource and request ID),
   `change.cleanup_retry`, `change.cleanup_retried`, `change.cleanup_failed` and `executor.inconsistent`.

### Executor IAM notes (checked against the Service Authorization Reference, 2026-12-04)

Every action, resource type and condition key in `iam-policy.json` was checked against the SAR pages for
[Amazon RDS](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonrds.html) and
[AWS KMS](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awskeymanagementservice.html):

- RDS keys used: `aws:ResourceTag/${TagKey}`, `aws:RequestTag/${TagKey}`, `aws:TagKeys` and `rds:TagsFromRequest`
  (listed for `AddTagsToResource`; true when tags are given explicitly in the request, false when they are
  inherited from a source). KMS keys used: `kms:ViaService` and `kms:GrantIsForAWSResource` (both listed for
  `CreateGrant`; `kms:ViaService` also for `DescribeKey`).
- `rds:snapshot-tag/${TagKey}` and `rds:cluster-snapshot-tag/${TagKey}` exist too, but the policy uses
  `aws:ResourceTag` throughout.
- Resource types: `ModifyDBInstance` needs `db`; `CreateDBSnapshot` needs `db` and `snapshot`;
  `CreateDBClusterSnapshot` needs `cluster` and `cluster-snapshot`; the two restores need `og`, `subgrp` and, for
  instances, `pg` (`cluster-pg` for clusters), with the source `snapshot`/`cluster-snapshot` optional;
  `CreateDBInstance` needs `db`; the deletes need `db`, `cluster`, `snapshot` or `cluster-snapshot`.
  The create and restore API calls also authorize `rds:AddTagsToResource` when they carry tags.

Known limits (none of this was tested against a real restricted principal; re-run the smoke script with the
executor's own profile to confirm):

- **Tag-on-create can't be tied to "the same request as a create".** No SAR key says a tag call is part of a
  create: `rds:TagsFromRequest` is also true for a plain `AddTagsToResource`. The tag-on-create statements are
  bounded by name instead:
  - only `dbops:cr`, `dbops:created-by` and `dbops:restore-test` may be set, and `dbops:created-by` must be
    `executor`;
  - the target must not carry the scope tag;
  - snapshots must be named `dbops-*` and databases `restoretest-*`.

  The statements that create, tag, delete or restore from executor snapshots all reach only `dbops-*` snapshots.
  **Residual risk:** a standalone call could add `dbops:created-by=executor` to a snapshot that a person named
  `dbops-*` by hand outside DB Ops. That snapshot could then be deleted or restored. Don't name your own
  snapshots `dbops-*`.
- **"A snapshot of an in-scope database" can't be expressed.** IAM sees the snapshot's own tags, not its source
  database's, so restores are allowed from snapshots carrying the scope tag, or `dbops-*` snapshots carrying
  `dbops:created-by=executor` (item 3 above).
- `DeleteDBCluster` lists `cluster-snapshot` as a required resource (the final snapshot). The executor always
  passes `SkipFinalSnapshot=true`, so no final snapshot is created and the policy doesn't grant one.
- The restore calls list optional dependent actions (`iam:PassRole`, `rds:AddRoleToDBCluster`,
  `rds:CreateTenantDatabase`, VPC-networking actions) that apply only to parameters the executor never passes, so
  they are not granted.

### Running the executor on ECS (or EKS)

- **Credentials:** a separate task definition with its own **task role** carrying
  `services/executor/iam-policy.json`, never agent-api's role. Don't set `AWS_PROFILE`, `EXECUTOR_AWS_PROFILE` or
  `AGENT_API_AWS_PROFILE`: the profile check is skipped when the container credentials endpoint (ECS) or a web
  identity token (EKS IRSA) is present. On EKS, use IRSA or Pod Identity with a service account of its own.
- **Proxy:** as for agent-api, add `169.254.170.2,169.254.170.23` to `NO_PROXY` if `HTTPS_PROXY` is set.
- **Secrets:** inject `DBOPS_SERVICE_TOKEN` and the database password from Secrets Manager or SSM Parameter Store.
- **Everything compose provided:** the same managed Postgres as agent-api for `DATABASE_URL`; run `dbops-migrate`
  (in the agent-api image) as a one-off task before deploying either service; `users.yaml` at `DBOPS_USERS_FILE`;
  a service discovery (or Service Connect) name for the frontend's `EXECUTOR_URL`. Run one executor task: the
  workers coordinate through Postgres leases, but one task is what has been tested.

## Test users

The password for every test user is `dbops-local`. Change the hashes in `config/users.yaml` with
`uv run python scripts/hash_password.py` before showing this to anyone outside your machine.

| User | Role | Usecases |
|---|---|---|
| `lakhan` | PRIVILEGED | approver |
| `ankit` | PRIVILEGED | DBA lead; requests resizes (shows the no-self-approval rule) |
| `geeta` | SAFE-WRITE | tags and snapshots |
| `amit` | READ | read-only viewer |

## Configuration

| Variable | Used by | Meaning |
|---|---|---|
| `AGENT_API_URL`, `EXECUTOR_URL`, `HEALTH_URL` | frontend | Base URLs of agent-api, the executor and (until part 4) the mock |
| `LLM_MODEL`, `LLM_API_KEY`, `LLM_API_BASE`, `DEEPSEEK_API_KEY` (or another provider's key), `AWS_PROFILE`, `AWS_MCP_MODE`, `AWS_MCP_ENDPOINT`, `DBOPS_SCOPE_TAG_KEY`, `DBOPS_SCOPE_TAG_VALUE`, `DBOPS_AWS_REGIONS` | agent-api | See Part 2 and `.env.example` |
| `DBOPS_SERVICE_TOKEN` | all | Shared secret sent as `X-DBOps-Service-Token` |
| `DBOPS_USERS_FILE` | all | Path to `users.yaml` (default `/config/users.yaml`) |
| `EXECUTOR_AWS_PROFILE`, `EXECUTOR_WORKERS`, `RESTORE_TEST_TIMEOUT_MINUTES`, `SNAPSHOT_TIMEOUT_HOURS`, `MODIFY_TIMEOUT_HOURS` | executor | See Part 3 and `.env.example`; the executor also reads `DATABASE_URL`, `DBOPS_SCOPE_TAG_KEY`, `DBOPS_SCOPE_TAG_VALUE` and `DBOPS_AWS_REGIONS` |
| `MOCK_TIME_SCALE` | mock | `1.0` for realistic delays, `0` to make runs and changes finish instantly |

## Mock behaviour worth knowing

When the frontend runs against the mock alone ("Run it without Docker"); in compose only the fleet panel and
fleet-health reports come from it.

- Chat messages containing `snapshot`, `tag`, `restore` or `resize` propose that change (if your role allows it);
  `fail` makes the run fail; anything else gets a read-only answer with two tool calls.
- Approving **CR-0139** always reports drift. A restore test of `legacy-reports-db` always ends with cleanup failed.
- CR-0135 stays scheduled until someone cancels it; CR-0136 is waiting for a cleanup retry.
- The fleet panel shows 6 of 14 databases needing attention; legacy-reports-db and prod-orders-db are CRITICAL.
- The old Health page is gone; a bookmarked /health URL shows "page not found" and opens Chat.

## Tests

```bash
uv sync
uv run pytest          # contracts, mock backend, frontend, agent-api, executor and dbops_core
uv run ruff check .
```

**Postgres tests** (migrations, locking, the executor's concurrent-approval tests) are skipped unless
`DBOPS_TEST_PG_URL` points at a database. A throwaway container:

```bash
docker run -d --rm --name dbops-pg-test -e POSTGRES_USER=t -e POSTGRES_PASSWORD=t -e POSTGRES_DB=t \
  -p 127.0.0.1:55432:5432 postgres:16
DBOPS_TEST_PG_URL=postgresql+psycopg://t:t@127.0.0.1:55432/t uv run pytest -q
docker stop dbops-pg-test
```
