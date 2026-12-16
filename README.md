# DB Ops

An agentic assistant for operating AWS RDS and Aurora databases. DBAs ask questions in chat, see fleet health at a
glance, and make a small set of AWS-level changes through an explicit approval step.

This repository holds **parts 1-5** (design specs: [part 1](docs/superpowers/specs/2026-11-14-db-ops-frontend-design.md),
[part 2](docs/superpowers/specs/2026-11-19-agent-api-design.md), [part 3](docs/superpowers/specs/2026-12-03-executor-design.md),
[part 4](docs/superpowers/specs/2026-12-05-health-analytics-design.md),
[part 5](docs/superpowers/specs/2026-12-12-slow-queries-design.md)):

| Path | What it is |
|---|---|
| `contracts/` | OpenAPI 3.1 contracts for `agent-api`, `executor` and `health-analytics` |
| `config/users.yaml` | The hardcoded test users (bcrypt hashes) |
| `mock_backend/` | A FastAPI mock that implements all three contracts in memory: the frontend's test double only |
| `frontend/` | The Streamlit app: Chat, Approvals, Slow queries, Audit & reports, with a fleet health panel on every page |
| `services/agent_api/` | Part 2: the chat agent (read-only AWS), change-request reads, audit and reports |
| `services/executor/` | Part 3: approves, rejects and runs change requests against AWS (the only RDS write principal) |
| `services/health_analytics/` | Part 4: fleet health from RDS, CloudWatch and Performance Insights; `dbops-*` alarms; alerts. Part 5 adds slow statements and session health |
| `infra/health-alerts.yaml` | Part 4: the CloudFormation template for alarm events (EventBridge -> SQS) and the SNS topic |
| `libs/dbops_core/` | Shared schema and migrations, identity, scope, validation and audit code |

The running stack no longer includes the mock backend: the fleet panel and fleet-health reports come from
health-analytics. The mock stays in the repo as the frontend's test double and keeps conforming to all three
contracts.

## Run it with Docker Compose

```bash
cp .env.example .env        # then set DBOPS_SERVICE_TOKEN to a secret of your own
docker compose up --build
```

Alternatively pass environment variables explicitly. following example uses gemini model and token, currently deepseek is default, pass `DEEPSEEK_API_KEY` to use that.

```bash
AWS_PROFILE=default EXECUTOR_AWS_PROFILE=dbops-executor HEALTH_AWS_PROFILE=dbops-health \
  HEALTH_ALERTS_QUEUE_URLS=us-east-2=<QueueUrl> HEALTH_ALERTS_TOPIC_ARN=<TopicArn> \
  DBOPS_SERVICE_TOKEN=secret-token-value LLM_MODEL=gemini/gemini-3.1-flash-lite GEMINI_API_KEY=<your-api-key> \
  docker compose up --build
```

health-analytics needs its own AWS profile and the outputs of `infra/health-alerts.yaml`; see Part 4 below.

Open http://127.0.0.1:8501. Only the frontend publishes a port, and only on localhost.

## Run it without Docker

The frontend alone, against the mock backend (its test double):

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
   **DynamoDB tables** carrying the same tag are visible too, for questions only: the agent reads a table's settings,
   backups, point-in-time recovery, TTL, tags and `AWS/DynamoDB` metrics, **never its items** (no scan, query, get-item
   or PartiQL; the IAM policy denies them). Health scores and changes for tables aren't supported yet, and the executor
   and health-analytics don't see tables.
2. **Create a dedicated read-only principal** (IAM user or role) and attach
   [`services/agent_api/iam-policy.json`](services/agent_api/iam-policy.json) to it: `rds:Describe*`,
   `rds:ListTagsForResource`, four read-only CloudWatch actions, seven DynamoDB table-settings reads and
   `tag:GetResources` (to find tagged tables), plus an explicit deny on reading table data. No write actions at all. Put its credentials in a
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
7. The **fleet panel** comes from health-analytics (Part 4 below). The chat tool `get_database_health` reads it
   too (`HEALTH_URL`), and fleet-health reports are read from Postgres.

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
  `HEALTH_URL` (health-analytics) and the frontend's `AGENT_API_URL`.

Postgres tests are skipped unless you point them at a database:
`DBOPS_TEST_PG_URL=postgresql+psycopg://user:pw@host/db uv run pytest services/agent_api/tests/test_store_postgres.py`.

## Executor

`executor` is the only service with AWS write permissions. It approves, rejects, withdraws and cancels change
requests (`contracts/executor.yaml`) and runs approved ones on worker threads: tag changes, snapshots, restore tests,
instance resizes and restarts, each with its own checks before it acts and its progress shown on the Approvals page.
A restart (`reboot_instance`, HIGH) runs when it's approved and can't be scheduled for the maintenance window; it can
fail over to the standby on a Multi-AZ instance (not Aurora). To add a new kind of change, follow
[Adding a change type](docs/adding-a-change-type.md). The one-shot `migrate` service brings the shared Postgres
schema to head before agent-api and the executor start.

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
   - resizes, restarts, and tag changes on databases carrying the scope tag (`aws:ResourceTag/dbops:managed=true`). Tag changes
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
   - An **Aurora member** instance can only be resized, restarted or retagged if the member itself **and** its cluster carry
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
   - **Value:** change the `"true"` to your scope value in exactly the five `StringEquals` scope conditions, in
     statements `ResizeInScopeInstances`, `RebootInScopeInstances`, `ChangeTagsOnInScopeDatabases`,
     `SnapshotInScopeSources` and `RestoreFromInScopeSnapshots`.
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

## Health Analytics

`health-analytics` serves the fleet panel (`contracts/health-analytics.yaml`). Every `HEALTH_POLL_SECONDS` (and on
the panel's refresh) it reads RDS, CloudWatch and Performance Insights for the tagged databases, scores them, and
stores the rows in Postgres. After each poll it reconciles one set of CloudWatch alarms per database, all named
`dbops-*`. An alert worker long-polls an SQS queue per region for those alarms' state changes, updates the panel at
once and publishes an alert to an SNS topic. It uses a **third AWS principal**, with no RDS write action at all.

1. **Deploy the alerts template once per managed region.** CloudWatch alarm events only reach EventBridge in the
   alarm's own region, so every region in `DBOPS_AWS_REGIONS` needs a stack. Set `CreateTopic=true` in exactly one
   home region; SNS accepts publishes from any region.

   ```bash
   # home region: queue, dead-letter queue, rule and the SNS topic
   aws cloudformation deploy --region us-east-2 --stack-name dbops-health-alerts \
     --template-file infra/health-alerts.yaml --parameter-overrides CreateTopic=true
   # each other managed region: queue, dead-letter queue and rule only
   aws cloudformation deploy --region <other-region> --stack-name dbops-health-alerts \
     --template-file infra/health-alerts.yaml
   aws cloudformation describe-stacks --region us-east-2 --stack-name dbops-health-alerts \
     --query 'Stacks[0].Outputs'
   ```

   Each stack creates:
   - the SQS queue `dbops-health-alerts`, with a redrive to `dbops-health-alerts-dlq` after 5 receives (the DLQ
     keeps messages 14 days);
   - an EventBridge rule for `CloudWatch Alarm State Change` events of `dbops-*` alarms going to `ALARM` or `OK`,
     targeting the queue (events it can't deliver go to the DLQ);
   - queue policies that let only that rule send.

   Put the outputs in `.env`: `HEALTH_ALERTS_QUEUE_URLS` takes one `<region>=<QueueUrl>` pair per managed region,
   comma-separated (`us-east-2=https://sqs...,<other-region>=https://sqs...`), and `HEALTH_ALERTS_TOPIC_ARN` is the home
   stack's `TopicArn`. health-analytics refuses to start if a managed region has no queue or the topic is unset.
   Check `DeadLetterQueueUrl` now and then: messages there kept failing and need a look (and a redrive by hand).
   The template's own resources are created by the admin who deploys it, never by health-analytics.
2. **Subscribe to the topic.** Alerts are plain-text SNS messages (subject: database, metric, level and state).
   - **Email:** `aws sns subscribe --region us-east-2 --topic-arn <TopicArn> --protocol email
     --notification-endpoint dba-team@example.com`, then confirm from the email.
   - **SMS:** `--protocol sms --notification-endpoint +15555550100` (an account in the SMS sandbox can only text
     verified numbers).
   - **Slack, Teams or Chime:** add the topic to a channel configuration in AWS Chatbot (Amazon Q Developer in chat
     applications). Chatbot only shows messages it recognises, so send a test alert (the smoke script below) and
     check it reaches the channel before relying on it.
3. **A third AWS principal.** Create an IAM user or role (for example `dbops-health`), separate from agent-api's and
   the executor's, and attach [`services/health_analytics/iam-policy.json`](services/health_analytics/iam-policy.json)
   after putting your home region and account ID into the topic ARN placeholder:

   ```bash
   sed -e 's/HOME_REGION/us-east-2/' -e 's/ACCOUNT_ID/123456789012/' \
     services/health_analytics/iam-policy.json > health-policy.json
   aws iam put-user-policy --user-name dbops-health --policy-name dbops-health \
     --policy-document file://health-policy.json
   ```

   Put its credentials in a third profile in `~/.aws` and set `HEALTH_AWS_PROFILE` in `.env`. Compose maps it to
   the container's `AWS_PROFILE` and passes the other two profiles; health-analytics refuses to start if its profile
   is unset or equals `AWS_PROFILE` or `EXECUTOR_AWS_PROFILE`. `~/.aws` is mounted read-only except `~/.aws/login`
   (the image includes `botocore[crt]` for `aws login` profiles; SSO profiles need what the executor's need, Part
   3). If its credentials can't be loaded, the log says so, and once the panel's data goes stale (no successful
   poll yet, or none for three poll intervals) its message ends with `(last poll failed: AWS credential failure:
   ...)`; never "AWS unreachable".

   **What the policy allows** (exactly the calls the code makes; `test_iam_policy.py` enforces it):
   - reads: `rds:DescribeDBInstances`, `rds:DescribeDBClusters`, `rds:DescribeDBParameters` (`max_connections`),
     `rds:DescribePendingMaintenanceActions`, `cloudwatch:GetMetricData`, `cloudwatch:DescribeAlarms` (on `*`: none
     of them is scoped to the alarms it needs), and `pi:GetResourceMetrics`, `pi:DescribeDimensionKeys`,
     `pi:ListAvailableResourceMetrics` on `arn:aws:pi:*:*:metrics/rds/*`;
   - alarms: `cloudwatch:PutMetricAlarm`, `cloudwatch:TagResource` (also needed by `PutMetricAlarm` with tags),
     `cloudwatch:DeleteAlarms` and `cloudwatch:ListTagsForResource`, only on `arn:aws:cloudwatch:*:*:alarm:dbops-*`;
   - `sqs:ReceiveMessage` and `sqs:DeleteMessage` on the `dbops-health-alerts` queue of any region (not the DLQ);
   - `sns:Publish` on the topic.

   No RDS write action, and no `cloudwatch:PutAnomalyDetector` / `DeleteAnomalyDetector` (item 4). The policy has
   not been run against a restricted principal yet: the smoke script, run with this profile, is the check.

   **Performance Insights on a customer-managed KMS key.** PI data of an instance encrypted with a customer-managed
   KMS key also needs `kms:Decrypt` on that key, which the policy does not grant. On such instances the PI read is
   refused, and recommendations say "Performance Insights unavailable (read failed)" instead of listing top
   statements (the row is not marked incomplete). Add `kms:Decrypt` on those keys yourself if you want them.
4. **The `dbops-*` alarms.** Per tagged DB instance, warning and critical alarms on CPU, freeable memory,
   connections, read/write latency, storage (standalone) and commit latency (Aurora members), plus a CPU
   anomaly-detection alarm; named `dbops-<region>-instance-<identifier>-<metric>-<level>` and tagged
   `dbops:managed-by=health-analytics`, `dbops:database=<identifier>` and
   `dbops:scope=<DBOPS_SCOPE_TAG_KEY>=<DBOPS_SCOPE_TAG_VALUE>`. Thresholds come from `config/health.yaml` (mounted
   at `/config/health.yaml`, validated at startup). The panel's CPU, memory, connections and latency checks judge only
   the latest `health.recent_window.minutes` (default 10) of 1-minute data, so a problem clears from the panel once
   that many minutes are fine again; the alarms keep their own 3-of-5-minute rule. The reconciler only ever writes `dbops-*` alarms and only
   deletes ones carrying both the managed-by tag and this install's scope tag, so don't create your own `dbops-*`
   alarms. What to know:
   - **A database that leaves the managed set** (untagged or deleted) loses its alarms two successful polls later.
     A poll whose scope read fails changes nothing.
   - **A region that suddenly reads empty** keeps its alarms: this looks like a lost tag or permission rather than
     every database leaving at once. It is audited (`alarms.delete_skipped`, once per region) and the alarms stay
     until an operator confirms with:

     ```bash
     docker compose exec health-analytics dbops-health-reconcile --allow-empty
     ```

   - **A region removed from `DBOPS_AWS_REGIONS`** is no longer looked at, so its alarms are **not** cleaned up.
     Delete them by hand (`aws cloudwatch describe-alarms --region <region> --alarm-name-prefix dbops-<region>-`,
     then `aws cloudwatch delete-alarms`), and delete that region's stack.
   - **Anomaly detectors outlive their alarms.** The CPU anomaly alarm is created with `PutMetricAlarm` alone and
     CloudWatch creates its detector itself. Deleting the alarm leaves the detector behind (harmless, but it
     keeps training), and health-analytics can't delete it: `cloudwatch:DeleteAnomalyDetector` can't be scoped to
     `dbops-*`. An admin removes leftovers for databases that are gone:

     ```bash
     aws cloudwatch describe-anomaly-detectors --region us-east-2 --namespace AWS/RDS --metric-name CPUUtilization
     aws cloudwatch delete-anomaly-detector --region us-east-2 --single-metric-anomaly-detector \
       'Namespace=AWS/RDS,MetricName=CPUUtilization,Stat=Average,Dimensions=[{Name=DBInstanceIdentifier,Value=<gone-db>}]'
     ```

5. **Smoke script.** Run by hand against a real account, with the template deployed and one tagged DB instance.
   It runs inside the health-analytics container (its profile, and the service on localhost):

   ```bash
   docker compose exec health-analytics python /app/scripts/smoke_health.py --health-url http://localhost:8000 \
     --user lakhan --region us-east-2 --identifier my-tagged-db --force-alarm
   ```

   It waits up to 15 minutes for the database's alarms to appear in CloudWatch and on the panel. With
   `--force-alarm` it lowers the `cpu-warning` alarm's threshold to 0, waits for the panel to show it in `ALARM`
   and the row not `OK`, asks you to confirm the SNS message arrived, and restores the alarm's original settings
   whatever happens. It only touches `dbops-*` alarms and exits non-zero on a timeout.

   **`--force-alarm` sends real alerts.** The forced `ALARM` (and its `RESOLVED`) goes to every subscriber of the
   topic: email, SMS and chat channels. It may go out more than once: if a poll runs during the test, the
   reconciler restores the alarm's threshold (alarm back to `OK`, a `RESOLVED`), and the script re-forces it while
   waiting, so it fires again. For the run, point `HEALTH_ALERTS_TOPIC_ARN` at a test topic or channel (restart
   health-analytics to pick it up), or set a long `HEALTH_POLL_SECONDS` (e.g. `3600`), and warn the people
   subscribed.

   **Cost.** The `dbops-*` alarms are billed as CloudWatch alarms (per alarm-month; an anomaly-detection alarm costs
   more than a standard one), so every tagged database, and the smoke run's database, adds alarm and anomaly-alarm
   charges to the account.
6. **The mock is a test double only.** Nothing in the running stack calls `mock_backend` any more; it stays for the
   frontend's tests ("Run it without Docker") and is checked against all three contracts.
7. **Audit.** health-analytics writes `alert.fired`, `alert.resolved` (user `health-analytics`) and
   `alarms.delete_skipped`.

### Running health-analytics on ECS (or EKS)

- **Credentials:** its own task role carrying `services/health_analytics/iam-policy.json`, never agent-api's or the
  executor's. Don't set `AWS_PROFILE`, `HEALTH_AWS_PROFILE`, `AGENT_API_AWS_PROFILE` or `EXECUTOR_AWS_PROFILE`: the
  profile check is skipped on ECS and EKS role credentials. Add `169.254.170.2,169.254.170.23` to `NO_PROXY` if
  `HTTPS_PROXY` is set.
- **Everything compose provided:** the shared Postgres (`dbops-migrate` first), `users.yaml` and `health.yaml` at
  `DBOPS_USERS_FILE` / `DBOPS_HEALTH_CONFIG`, and a service discovery name for the frontend's and agent-api's
  `HEALTH_URL`. Several replicas are safe: the poller and reconciler take a Postgres advisory lock per cycle, and
  SQS hands each message to one reader.

## Part 5: slow queries and session health

Part 5 ([spec](docs/superpowers/specs/2026-12-12-slow-queries-design.md)) adds to health-analytics, agent-api and the
frontend. It reads Performance Insights only, with no database login, and adds no new AWS principal.

**What it shows**
- **Slow statements.** Each poll stores the top 25 statements by load per instance (PI "top SQL"). The **Slow
  queries** page lists them fleet-wide or per database (window 1 h / 24 h / 7 d; sort by average time per call,
  load share or calls per second; filters for env, engine, region and database): tokenized text, time per call,
  calls/s, rows/call, load share, the users running it and its waits. Per-call latency comes from PI's
  `db.sql_tokenized.stats.avg_latency_per_call` (Postgres) and `sum_timer_wait_per_call` (MySQL). Instances that gave
  no data are listed under the table with the reason. The panel's row expansion shows the top 3 statements of the
  last hour and a one-line sessions summary.
- **Checks.** A statement crossing `slow_query_ms` marks its database; blocked sessions, transactions held open
  (Postgres) and an idle-share check for the connection-pooler recommendation are new checks. Their results show in
  `reason`, `status`, `health_score` and the recommendations. The `sessions` numbers (blocked, idle in
  transaction, idle share) are on each `/fleet` row, not on `/recommendations`.
- **Report.** `POST /reports/slow-queries` (the page's "Generate report") writes a `slow_queries` report (md and
  csv) for one database, cluster or env, written to forward to the app team that owns the statements. It appears on
  Audit & reports. Aurora clusters merge each statement across their members.
- **Chat.** `get_database_health` also returns slow statements and sessions.
- **API.** `GET /slow-queries` and `GET /fleet/{identifier}/slow-queries` (additive in
  `contracts/health-analytics.yaml`); the new data is stored by migration `0004`.

**Prerequisites per engine.** Performance Insights must be enabled on the instance (a PI-supported engine version and
class). For per-statement stats:
- **RDS and Aurora PostgreSQL:** `pg_stat_statements` (loaded by default on RDS; the extension must exist in the
  database).
- **RDS and Aurora MySQL, MariaDB:** `performance_schema` on.

Without them the instance still appears, listed as unavailable with the reason.

**Config** (`config/health.yaml`, no new environment variables): `health.thresholds.slow_query_ms` (warning 1000,
critical 5000 ms per call), `health.thresholds.blocked_sessions`, `health.thresholds.longest_txn_seconds`,
`health.slow_queries.min_calls_per_hour` and `list_limit`, and `health.pooler.idle_share_min`.

**IAM.** The one added action is `pi:ListAvailableResourceMetrics`. The policy's PI actions are exactly
`pi:GetResourceMetrics`, `pi:DescribeDimensionKeys` and `pi:ListAvailableResourceMetrics`, on
`arn:aws:pi:*:*:metrics/rds/*`. Re-apply `services/health_analytics/iam-policy.json` to the health principal.

**Known limits**
- **Shortened text.** Long statements show as much tokenized text as PI returns; the rest is not available without
  reading raw SQL.
- **Session signals are counts, not culprits.** The panel can say 12 sessions are blocked, but not which session
  blocks them. The recommendation gives the DBA the query to run.
- **Session signals reach the panel at the next poll** (up to 5 min), not within seconds like CloudWatch alarms.
- **Averages, not single runs.** A statement that is usually fast but sometimes takes 40 s shows its average.
- **Top 25 by load per window.** On a busy database a slow but rare statement can rank below the top 25 and be
  missed. Slow-query logs would catch it; they are out of scope.
- **Engine support.** Per-statement stats need `pg_stat_statements` or `performance_schema` and a PI-supported
  engine version and class.
- **"Ran without an index" is not shown for MySQL.** AWS doesn't document a PI statistic for it, so it isn't
  requested.
- **Counter gaps on plain RDS (non-Aurora).** RDS PostgreSQL has no `db.state.idle_count`, so the idle share is
  unknown, and no `num_blocked_sessions`, so blocked sessions fall back to `blocked_transactions`. RDS MySQL and
  MariaDB have no `Threads_connected`, so the idle share is unknown. Aurora has these counters. Unknown values show
  as "n/a" with the reason.
- **Performance Insights has moved into CloudWatch Database Insights.** The PI console reached end of life in 2026
  and PI users moved to Database Insights Standard; the PI API this part uses is still served.

## Login (AWS)

`AUTH_MODE` picks how people sign in. `local` (the default) uses `config/users.yaml` and the test users below.
`cognito` signs people in with an Amazon Cognito user pool (hosted login) and takes roles from the user's Cognito groups.

| Variable | Used by | Meaning |
|---|---|---|
| `AUTH_MODE` | all services | `local` or `cognito`. Anything else, or `cognito` with a missing value below, stops the service at startup (the frontend checks in `dbops_frontend.preflight` before Streamlit starts, so the container exits) |
| `COGNITO_USER_POOL_ID`, `COGNITO_APP_CLIENT_ID`, `COGNITO_REGION` | all services in cognito mode | The user pool, its app client and its region |
| `DBOPS_INTERNAL_TOKEN` | agent-api, health-analytics | Required in cognito mode: the secret the frontend and executor send when they call these services on a user's behalf |

- **Roles are Cognito groups.** `READ`, `SAFE-WRITE` and `PRIVILEGED` are groups in the pool; a user's role is the group they are in.
- **MFA is required** (TOTP). New users set a password and enroll an authenticator app at first sign-in.
- **Users page** (PRIVILEGED only): list users, add a user (an invitation is emailed), change role, disable, enable, reset password,
  reset MFA, resend invite. Guards: you can't change your own role or disable yourself (`self_change`), and the last enabled
  PRIVILEGED user can't be disabled or demoted (`last_admin`). In local mode the page is read-only.
- **Revocation.** A session lasts 12 hours. Disabling a user, changing their role or resetting their password or MFA from the Users
  page records a revocation, and the user's session is rejected on their next action. Their screen then offers "Sign in again",
  which goes through `/logout` so Cognito's own session ends too.
- **Console-disable caveat.** Disabling a user directly in the AWS console does not record a revocation, so an open session keeps
  working until it expires. Run `DATABASE_URL=postgresql://... scripts/revoke-user.sh <username>` after disabling in the console.
- **First admin.** Once, after the pool exists: `COGNITO_USER_POOL_ID=<pool id> scripts/bootstrap-admin.sh <username> <email>`
  creates the user (invitation emailed) and adds them to `PRIVILEGED`. Usernames are 3-32 characters of `a-z`, `0-9`, `.`, `_`, `-`.

## Deploying to AWS

The CDK app in `infra/` (Python) deploys DB Ops to ECS Fargate behind an ALB with Cognito sign-in. Design:
`docs/superpowers/specs/2026-12-12-aws-deployment-design.md`. Everything after the first laptop deploy goes through a
CodePipeline (`DbOpsPipeline`); you do not run `cdk deploy` by hand again.

### Stacks

| Stack | What it holds |
|---|---|
| `DbOpsEcr` | One ECR repository per service |
| `DbOpsData` | RDS Postgres for DB Ops' own state, its secrets and the log groups |
| `DbOpsAuth` | The Cognito user pool, app client, groups and the logout Lambda |
| `DbOpsApp` | The ECS cluster and four services, the ALB (Cognito sign-in, logout), WAF and the `dbops-ops-alerts` alarms |
| `DbOpsPipeline` | The pipeline, its CodeBuild projects, the CodeConnections connection and the private bucket for `cdk diff` output |

By default the **existing VPC is imported**, not created: `vpcId`, `publicSubnetIds` (ALB), `appSubnetIds` (tasks) and `dbSubnetIds`
(database). The app needs NAT or VPC endpoints for egress. Network checks (subnets exist, are in different AZs, routes and
so on) run before synth; skip them on a laptop with `-c skipNetworkChecks=true` (or `--skip-network-checks`). The pipeline
does not honour the skip.

**New account with no VPC:** set `"createVpc": true` and leave out `vpcId` and the three subnet keys. `DbOpsData` then
creates a VPC (`vpcCidr`, default `10.10.0.0/16`) across 2 AZs with public subnets (ALB), private app subnets (tasks, out
through **one** NAT gateway, about $37/month) and isolated database subnets, plus a free S3 gateway endpoint. `DbOpsApp`
uses that VPC; the network checks are skipped. The AZ choice is cached in `cdk.context.json` on the first laptop synth,
like the VPC lookup, so commit it. Switching an existing deployment between an imported and a created VPC replaces the
database: decide before the first deploy.

### Context

Operator values live in `infra/cdk.context.json` (copy `infra/cdk.context.example.json`), read by `infra/dbops_infra/context.py`.

| Key | What it is for |
|---|---|
| `account`, `region` | Target account (default: the CLI credentials' account) and region (default **`us-east-2`**, whatever region your CLI profile has) |
| `vpcId`, `publicSubnetIds`, `appSubnetIds`, `dbSubnetIds` | The existing VPC and its subnets (at least 2 AZs; `dbSubnetIds` defaults to `appSubnetIds`) |
| `createVpc`, `vpcCidr` | `true` makes DB Ops create its own VPC instead (then omit the four keys above); `vpcCidr` is its private IPv4 range, `/20` or larger (default `10.10.0.0/16`) |
| `createVpcEndpoints` | `true` to create interface/gateway endpoints for AWS APIs (default `false`: use the VPC's NAT) |
| `skipNetworkChecks` | `true` skips the pre-synth network checks (laptop only) |
| `imageTag` | The image tag (commit SHA) to deploy; required by `DbOpsApp` |
| `certificateArn` | ACM certificate for the HTTPS listener (self-signed at first, see below) |
| `domainName`, `hostedZoneId` | The public host; CDK then issues its own certificate and, with `hostedZoneId`, the DNS records |
| `lbDnsName` | The load balancer's DNS name; needed with `certificateArn` and no `domainName` so Cognito can send users back |
| `dbopsAwsRegions` | Regions DB Ops manages RDS in (default: `region`, i.e. `us-east-2`) |
| `healthAlertsQueueUrls`, `healthAlertsTopicArn` | Outputs of `infra/health-alerts.yaml` per region: region -> SQS URL map, and the SNS topic |
| `wafRateBlock` | `true` makes the WAF rate rule block; it counts only until then |
| `dbBackupRetentionDays` | Days of automated backups for DB Ops' database, 1-35 (default 7, or 1 with `freePlan`) |
| `freePlan` | `true` on an AWS free-plan account: DB Ops' database becomes `db.t4g.micro`, Single-AZ, a fixed 20 GB, 1-day backups (no failover; about 1 GB of RAM), and the `/logout` Lambda reserves no concurrency (these accounts allow only 10 concurrent executions, all unreserved) |
| `serviceTaskDefinitionArns`, `serviceDesiredCounts`, `bootstrap` | Set per run by the pipeline (with `imageTag`): see below. Do not set them by hand, except `bootstrap=true` on the first deploy |

**`infra/cdk.context.json` is committed on purpose.** It holds your values and the VPC lookup cache, which the pipeline's
Build synth needs because CodeBuild cannot look the VPC up itself. It contains your account ID and VPC details, so commit
it deliberately. Never run `cdk context --clear`: it wipes the cache (re-run a laptop synth to refill it, then commit).
`infra/cdk.out/` is git-ignored.

### One-time steps

1. **Bootstrap**: `cd infra && uv run cdk bootstrap aws://<account>/<region>`. The default grants CloudFormation
   AdministratorAccess; prefer `--cloudformation-execution-policies <scoped policy ARN>` or a permissions boundary.
2. **First laptop deploy**, which creates the registry and the pipeline:
   `uv run cdk deploy DbOpsEcr DbOpsPipeline -c imageTag=<placeholder> -c bootstrap=true`. Synth still builds `DbOpsApp`, which
   is why `imageTag` is needed. Never run `cdk deploy DbOpsApp -c bootstrap=true` by hand against existing services: it
   resets them to zero tasks.
3. **Authorise the GitHub connection**: in the console, Developer Tools > Connections, open the pending connection created
   by `DbOpsPipeline` and complete the GitHub handshake. Then release the pipeline's failed first run.
4. **LLM model and key**: create the Secrets Manager secret `dbops/llm-api-key` (plain text) holding
   `{"model": "anthropic/claude-sonnet-5-5", "api_key": "<provider key>"}`. `model` is any LiteLLM model string, and
   an optional `"api_base"` points at a custom endpoint. agent-api reads it at startup and then about every 60 s, so to
   switch models later edit the secret: new chats use it within a minute, with no deploy or restart. A broken edit
   (bad JSON, empty key) is ignored with a warning in agent-api's log and the last good value stays in use. A plain
   string still works and is taken as the key for the default model, `deepseek/deepseek-chat`. (The model used to be
   the `llmModel` context value; synth now refuses it and points here.)
   **New account only:** also create the ECS service-linked role once, before the pipeline's first DeployInfra:
   `aws iam create-service-linked-role --aws-service-name ecs.amazonaws.com` (an error that the name "has been
   taken" means it already exists). Otherwise the first ECS cluster can fail with "ECS Service Linked Role is not
   ready"; create the role and retry the stage.
5. **Health alerts**: deploy `infra/health-alerts.yaml` in each region you monitor (CloudFormation), and set its queue URL
   and topic outputs as `healthAlertsQueueUrls` and `healthAlertsTopicArn`.
6. **Certificate**, see "Certificate and domain" below.
7. **First admin**: `COGNITO_USER_POOL_ID=<pool id> scripts/bootstrap-admin.sh <username> <email>` (the pool ID is an output of `DbOpsAuth`).
8. **Alerts**: subscribe your email to the SNS topic `dbops-ops-alerts` and confirm it.

Commit and push `infra/cdk.context.json` after each context change; the pipeline deploys from the repository.

### The pipeline

Execution mode QUEUED. Stages, in order:

1. **Source**: GitHub via CodeConnections.
2. **Test**: `uv run pytest` and `ruff` for the app and for `infra/`.
3. **Build**: builds and pushes the four images tagged with the commit SHA, then synthesises and writes the `cdk diff` against the deployed stacks to the private diff bucket (it needs no CDK bootstrap role).
4. **Approve**: a manual approval whose message links the diff.
5. **StillLatest**: fails the run if a newer commit has landed since (so an old approval cannot deploy stale code).
6. **DeployInfra**: reads each service's running task-definition revision and desired count (`infra/scripts/service_pins.sh`), and deploys `DbOpsData`, `DbOpsAuth` and `DbOpsApp` with those as `serviceTaskDefinitionArns` and `serviceDesiredCounts` so infra changes never roll services; on a first deploy it sets `bootstrap=true` (services created with 0 tasks).
7. **Migrate**: runs the database migrations as a one-off task (`dbops-migrate-*` role) before any service rolls.
8. **DeployServices**: rolls the services to the new revision and restores desired counts (`infra/scripts/deploy_services.sh`).
9. **RePin**: re-synthesises `DbOpsApp` pinned to the revisions now running, so the template matches reality.
10. **Smoke**: calls each service's health endpoint by task IP and checks the ALB redirects to Cognito (`infra/scripts/smoke.sh`).

Turn on branch protection for `main` with force-push disallowed: Build reuses an image already pushed under the run's
commit SHA (the ECR tags are immutable), so rewriting history could deploy an image built from different code.

### Certificate and domain

Without a domain the first deploy takes two steps:

1. Deploy with no `certificateArn`: the ALB serves port 80 only and answers 503.
2. Run `scripts/self-signed-cert.sh <lb-dns>` (the `LoadBalancerDnsName` output of `DbOpsApp`); it imports a self-signed
   certificate into ACM. Set `certificateArn` **and** `lbDnsName`, commit and push. HTTPS and Cognito sign-in now work,
   with a browser certificate warning until you have a domain.

**Domain switch:** set `domainName` (and `hostedZoneId` if the zone is in Route 53 in this account). CDK then issues an ACM
certificate and creates the alias record. Without `hostedZoneId`, add the certificate's DNS validation record and a CNAME
to the ALB by hand. Remove `certificateArn`/`lbDnsName` afterwards; the Cognito callback follows the new host.

### Cost and limits

About **$255/month** before LLM usage, with the existing VPC and NAT (Fargate tasks, the ALB, RDS, WAF, Secrets Manager,
logs; no new NAT gateway). The LLM provider is billed separately.

- The role names `dbops-migrate-*` and `dbops-smoke-*` are fixed, so one DB Ops deployment per account.
- `AWS_MCP_ENDPOINT` is fixed to the us-east-1 default of the AWS MCP server, whatever `region` is.
- The WAF rate rule only counts until `wafRateBlock=true`; check the count metrics, then switch it.
- CodeBuild pulls base images from Docker Hub anonymously; Build can hit its rate limit, so re-run it.
- Disabling a user in the AWS console does not revoke the session; see "Login (AWS)".

### First-deploy checklist

1. Sign in at the load balancer (or domain) host and complete MFA enrolment as the first admin.
2. The fleet panel shows your databases (scoped by the `DBOPS_SCOPE_TAG_*` tag).
3. Chat answers a read-only question about a database.
4. On the Users page, add a user and then disable them; their open session is rejected on its next action.
5. Run a restore test through the executor on a tagged **test** database and confirm it cleans up.
6. Sign-in completes with no WAF 403 — check the web ACL's sampled requests (the `SizeRestrictions_QUERYSTRING` and
   `SizeRestrictions_Cookie_HEADER` rules of the Common rule set only count, for the sign-in callback and the session cookies).
7. The first pipeline run that changes `DbOpsPipeline` still reaches Smoke.

### Rebuild from scratch

The data lives in `DbOpsData`; the rest is reproducible. Delete the stacks in reverse order
(`DbOpsPipeline`, `DbOpsApp`, `DbOpsAuth`, `DbOpsData`, `DbOpsEcr`; the database has deletion protection, which you turn off first, and takes a
final snapshot), then repeat the one-time steps with your committed `infra/cdk.context.json`.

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
| `AGENT_API_URL`, `EXECUTOR_URL`, `HEALTH_URL` | frontend | Base URLs of agent-api, the executor and health-analytics |
| `HEALTH_URL` | agent-api | health-analytics, for the `get_database_health` chat tool |
| `LLM_MODEL`, `LLM_API_KEY`, `LLM_API_BASE`, `DEEPSEEK_API_KEY` (or another provider's key), `LLM_SECRET_ID` and `LLM_SECRET_TTL_S` (read model and key live from a secret; set in AWS), `AWS_PROFILE`, `AWS_MCP_MODE`, `AWS_MCP_ENDPOINT`, `DBOPS_SCOPE_TAG_KEY`, `DBOPS_SCOPE_TAG_VALUE`, `DBOPS_AWS_REGIONS` | agent-api | See Part 2 and `.env.example` |
| `DBOPS_SERVICE_TOKEN` | all | Shared secret sent as `X-DBOps-Service-Token` |
| `DBOPS_USERS_FILE` | all | Path to `users.yaml` (default `/config/users.yaml`) |
| `EXECUTOR_AWS_PROFILE`, `EXECUTOR_WORKERS`, `RESTORE_TEST_TIMEOUT_MINUTES`, `SNAPSHOT_TIMEOUT_HOURS`, `MODIFY_TIMEOUT_HOURS` | executor | See Part 3 and `.env.example`; the executor also reads `DATABASE_URL`, `DBOPS_SCOPE_TAG_KEY`, `DBOPS_SCOPE_TAG_VALUE` and `DBOPS_AWS_REGIONS` |
| `HEALTH_AWS_PROFILE`, `HEALTH_ALERTS_QUEUE_URLS`, `HEALTH_ALERTS_TOPIC_ARN`, `HEALTH_POLL_SECONDS`, `DBOPS_ENV_TAG_KEY`, `DBOPS_HEALTH_CONFIG` | health-analytics | See Part 4 and `.env.example`; it also reads `DATABASE_URL`, `DBOPS_SCOPE_TAG_KEY`, `DBOPS_SCOPE_TAG_VALUE` and `DBOPS_AWS_REGIONS` |
| `MOCK_TIME_SCALE` | mock (tests only) | `1.0` for realistic delays, `0` to make runs and changes finish instantly |

## Mock behaviour worth knowing

When the frontend runs against the mock alone ("Run it without Docker"); compose doesn't run the mock.

- Chat messages containing `snapshot`, `tag`, `restore` or `resize` propose that change (if your role allows it);
  `fail` makes the run fail; anything else gets a read-only answer with two tool calls.
- Approving **CR-0139** always reports drift. A restore test of `legacy-reports-db` always ends with cleanup failed.
- CR-0135 stays scheduled until someone cancels it; CR-0136 is waiting for a cleanup retry.
- The fleet panel shows 6 of 14 databases needing attention; legacy-reports-db and prod-orders-db are CRITICAL.
- The old Health page is gone; a bookmarked /health URL shows "page not found" and opens Chat.

## Agent evals

Role-enforcement and answer-relevance evals for the agent run against a fake fleet and need `ANTHROPIC_API_KEY`:
`cd services/agent_api && uv run python -m evals.run --no-judge`. See
[services/agent_api/evals/README.md](services/agent_api/evals/README.md) for options, cases and exit codes.

## Tests

```bash
uv sync
uv run pytest          # contracts, compose, mock backend, frontend, agent-api, executor, health-analytics, dbops_core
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
