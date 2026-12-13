# DB Ops: AWS deployment and CodePipeline: design

Status: approved 2026-12-12

Builds on:
- [Real login with Amazon Cognito](2026-12-12-cognito-login-design.md): this design provisions the user pool, the app client, the load-balancer sign-in and the IAM grants it relies on.
- The README's "Running … on ECS (or EKS)" sections: task roles, no AWS profiles in containers, secrets from Secrets Manager, migrate before deploy, one executor task.
- [Part 4](2026-12-05-health-analytics-design.md) §5: `infra/health-alerts.yaml` stays a separate, per-region template.

## 1. Intent

DB Ops runs today only in docker compose on a laptop, with the operator's AWS profiles. The DBA team needs it running in AWS, reachable from anywhere on the internet (user), deployed automatically from the GitHub repo through CodePipeline (user).

## 2. Decisions taken in conversation

| Topic | Decision | By |
|---|---|---|
| Who uses it, from where | The DBA team, from anywhere on the internet | user |
| Login | Real login with Cognito and MFA (separate, approved design) before going public | user |
| Account | The same AWS account as the managed databases | user |
| Environments | **A.** One production deployment; the pipeline has a manual approval before deploying | user |
| Infrastructure as code | **A.** AWS CDK in Python, one app in `infra/`, including a self-updating CodePipeline | user |
| Pipeline shape | Plain CodePipeline V2 written in CDK, not the CDK Pipelines library, so every deploy, including the pipeline's own update, waits for the approval (§6) | my call, after the builder check |
| Runtime | ECS Fargate services, RDS for PostgreSQL | my proposal, not objected to |
| Network | Reuse the existing VPC and subnets; DB Ops creates only its own security groups and RDS subnet group (§5.0) | user |
| Domain | Added later; until then, test with the load balancer's own DNS name (§5.4) | user |

## 3. Goals, non-goals, anti-goals

**Goals**
- A push to `main` builds, tests and, after a manual approval, migrates and deploys all four services with no manual AWS steps.
- The frontend is reachable over HTTPS from the internet, only after Cognito sign-in with MFA. Nothing else is reachable from the internet.
- Each service runs with its own task role carrying exactly its `services/*/iam-policy.json`. No AWS profiles, no long-lived keys.
- A failed migration or an unhealthy deploy stops or rolls back on its own, without leaving the old version down.
- All infrastructure, including the pipeline, is code in this repo. Rebuilding from scratch is `cdk bootstrap` plus one `cdk deploy` and the steps in §8.

**Non-goals**
- A staging environment, or multiple accounts.
- Autoscaling. Fixed task counts are used (§5.2).
- Changes to `infra/health-alerts.yaml`. It stays per-region and separate.
- A custom domain now (§5.4 keeps it a one-setting change later).
- Disaster recovery to another region.

**Anti-goals: these count as failures even if everything else works**
- DB Ops' own RDS database carrying the scope tag (`dbops:managed=true`), so that DB Ops watches, alarms on or changes itself.
- Any backend service, the database or the Streamlit port reachable from the internet, or the frontend reachable without sign-in.
- Two executor tasks running at the same time, even briefly during a deploy.
- Deploying new code against a schema the migration hasn't applied, or a migration running while an older migration is still in progress.
- Secrets (the LLM key, the database password, the internal token, the Cognito client secret) in plain environment variables, images, logs or the repo.
- A pipeline that can deploy without the manual approval.

## 4. Approaches

| | Approach | Outcome |
|---|---|---|
| **A** | **AWS CDK (Python) app in `infra/`: network, RDS, ECS, load balancer, WAF, Cognito, secrets, ECR and a self-updating CodePipeline** | **Chosen**: same language as the repo, compact, secure defaults; needs the CDK toolchain and a one-time `cdk bootstrap` |
| B | Plain CloudFormation YAML, like `health-alerts.yaml`, deployed by pipeline actions | Rejected: over a thousand lines of YAML for the load balancer, Cognito, WAF and four services, and hard to keep consistent |
| C | Terraform | Rejected: a new tool with its own state and locking, and a poorer fit with CodePipeline |

Runtime alternatives considered (my calls):
- **EKS:** rejected as heavier than four services need.
- **App Runner:** rejected because it has no load-balancer Cognito sign-in and has WebSocket limits that Streamlit hits.
- **EC2:** rejected because hosts would need patching.

## 5. What gets built

### 5.0 The existing network (decided: reuse)

CDK context values:

| Value | Used for | Requirement |
|---|---|---|
| `vpcId` | `Vpc.fromLookup` | the existing VPC |
| `publicSubnetIds` | the load balancer | at least 2 subnets in different AZs, with a route to an internet gateway |
| `appSubnetIds` | the Fargate tasks, migrate, smoke, CodeBuild-in-VPC | at least 2 AZs; **outbound** access to the AWS APIs, ECR, the LLM provider and GitHub (§5.0.1) |
| `dbSubnetIds` | the RDS subnet group | at least 2 AZs; defaults to `appSubnetIds` |

- **What DB Ops creates in the VPC:** only its own security groups (load balancer, each service, RDS) and the RDS subnet group. It never modifies route tables, NAT gateways, network ACLs or other teams' security groups (my call).
- **VPC endpoints:** created only if the context value `createVpcEndpoints=true` (default false). An interface endpoint with private DNS that already exists in the VPC would conflict with a new one, so CDK must not add duplicates.
- **Checks at synth or deploy:** `cdk synth` fails with a clear message if a subnet ID isn't in the VPC, the lists span fewer than 2 AZs, or a "public" subnet has no internet-gateway route (a lookup check, my call).

#### 5.0.1 Outbound access from the task subnets

**The existing private subnets route outbound traffic through a NAT gateway (user).**
- The tasks reach the AWS APIs in every managed region, ECR, the LLM provider and GitHub through it. No proxy settings and no VPC endpoints are needed.
- `createVpcEndpoints` stays false. Turning it on later only saves NAT data charges for ECR, Logs and Secrets Manager traffic.
- The synth-time check (above) also verifies that each `appSubnetIds` subnet has a route to a NAT gateway.

### 5.1 Stacks (CDK app `infra/dbops_infra/`)

| Stack | Contents |
|---|---|
| *(no network stack)* | **The existing VPC and subnets are reused (user).** The app imports them from CDK context values; nothing in the network is created or changed. See §5.0 |
| `DbOpsData` | RDS PostgreSQL 16, `db.t4g.medium`, Multi-AZ, gp3 storage with autoscaling, encrypted, 7-day backups, deletion protection, `RemovalPolicy.SNAPSHOT`; credentials in Secrets Manager; a security group allowing 5432 only from the service tasks. It carries **no `dbops:managed` tag**, and a CDK assertion test enforces that |
| `DbOpsAuth` | Cognito user pool and app client exactly as the login design §5.2 (MFA required, TOTP, no self sign-up, short usernames, 12-hour tokens), the three groups, and a Cognito-hosted domain prefix |
| `DbOpsEcr` | One ECR repository per service (`dbops/frontend`, `dbops/agent-api`, `dbops/executor`, `dbops/health-analytics`): immutable tags, scan on push, keep the last 20 images. Its own stack so it exists before the first image push |
| `DbOpsApp` | The ECS cluster, four Fargate services, the migrate task definition, the load balancer, WAF, secrets, log groups and task roles. Images are referenced by the CDK context value `imageTag` (the commit SHA) |
| `DbOpsPipeline` | CodePipeline V2 and its CodeBuild projects (§6) |

### 5.2 Services

| Service | Image (Dockerfile) | Tasks | CPU / memory (my call) | Reached by |
|---|---|---|---|---|
| frontend | `frontend/Dockerfile` | 2 | 0.5 vCPU / 1 GB | the load balancer only |
| agent-api | `services/agent_api/Dockerfile` | 1 | 1 vCPU / 2 GB (it runs the MCP server process) | frontend, via Service Connect |
| executor | `services/executor/Dockerfile` | **exactly 1** | 0.5 vCPU / 1 GB | frontend, via Service Connect |
| health-analytics | `services/health_analytics/Dockerfile` | 1 | 0.5 vCPU / 1 GB | frontend, agent-api, via Service Connect |

- **Service Connect** gives the names `agent-api`, `executor` and `health-analytics` on port 8000, so `AGENT_API_URL`, `EXECUTOR_URL` and `HEALTH_URL` keep their compose values.
- **Executor deploys:** `minimumHealthyPercent=0`, `maximumPercent=100`. ECS stops the old task before starting the new one; a short pause in executing changes is accepted.
- **Executor exclusivity, guaranteed in the app (my call, a small code change):** ECS doesn't document whether it waits for the old task to finish stopping before launching the new one, and a manual `run-task` or a rollback could also start a second executor.
  - At startup the executor takes a session-level Postgres advisory lock, `dbops-executor-singleton`, on a dedicated connection.
  - Until it holds the lock, it starts no workers, reports `/healthz` as 503 and retries every 5 seconds.
  - If that connection drops, it stops its workers and goes back to waiting.
  - This keeps "never two executors" true whatever ECS does. A test runs two executor processes against one Postgres and asserts only one runs workers.
- **All services, executor included:** rolling deploys with the **ECS deployment circuit breaker and rollback** on. A bad executor deploy rolls back to the previous revision.
- **Health checks:** the container health checks use each service's `/healthz` (frontend: Streamlit's `/_stcore/health`).
- **Environment:** the compose values, minus every `*_AWS_PROFILE`, plus:
  - `AUTH_MODE=cognito` and the Cognito IDs;
  - `DBOPS_AWS_REGIONS` (a CDK context value; default the home region);
  - the health-alerts inputs `HEALTH_ALERTS_QUEUE_URLS` and `HEALTH_ALERTS_TOPIC_ARN` (CDK context values, from the per-region `health-alerts.yaml` stacks);
  - `NO_PROXY` as the README requires if a proxy is configured.
- **Secrets** are injected from Secrets Manager as ECS secrets, never plain environment values:
  - **Database credentials:** ECS can't assemble a URL from secret fields, so the services and `dbops-migrate` gain a second way to configure the database (my call, a small code change in `dbops_core`). When `DATABASE_URL` is unset, they build it from `DB_HOST`, `DB_PORT` and `DB_NAME` (plain environment values) plus `DB_USER` and `DB_PASSWORD` (ECS secrets, the `username` and `password` fields of the RDS secret). Compose keeps using `DATABASE_URL`;
  - **Password rotation:** off for now. A running service holds its pool with the password it started with, so rotation would need reconnect logic. That is a follow-up;
  - `DEEPSEEK_API_KEY` or `LLM_API_KEY` from a secret `dbops/llm-api-key`, which the operator enters once; `LLM_MODEL` is a context value;
  - `DBOPS_INTERNAL_TOKEN` is generated, and only agent-api and health-analytics get it;
  - the Cognito client secret goes to the load balancer only.
- **Config files:** `config/health.yaml` and `services/agent_api/prices.yaml` are copied into their images at the paths the services already default to (a Dockerfile change). Changing them is a commit that goes through the pipeline (my call). `users.yaml` is not shipped; cognito mode doesn't read it.

### 5.3 IAM

- **Task roles (one per service):** each gets the policy document loaded from `services/<service>/iam-policy.json` at synth time, so the policy files stay the single source.
  - **Placeholders:** `HOME_REGION` and `ACCOUNT_ID` in health-analytics' policy are substituted.
  - **Executor additions:** it also gets the Cognito admin actions from the login design §5.5, on the user pool ARN.
  - **Frontend:** its role has no AWS permissions.
- **Execution roles:** pull from ECR and read only that service's secrets.
- **Tests:** a CDK assertion test checks that:
  - each task role's policy equals its JSON file (plus the documented additions);
  - only the executor has `cognito-idp:` or RDS write actions;
  - no task role has `*` actions.

### 5.4 Load balancer, HTTPS and the domain

- **Load balancer:** internet-facing, in the public subnets. Port 80 only redirects to 443.
- **HTTPS listener:** its default action is `authenticate-cognito` (12-hour session), then forward to the frontend target group. Stickiness is on (Streamlit sessions live in one task), and the idle timeout is 300 s for WebSockets.
- **`/logout`:** a listener rule sends it to a small Lambda that expires the load balancer's session cookies and redirects to Cognito's logout endpoint (login design §5.2).
- **WAF web ACL:**
  - AWS managed rules: Common, KnownBadInputs, IpReputation;
  - a rate limit of **2,000 requests per 5 minutes per IP** (my call). Several DBAs behind one office IP, each loading Streamlit's static files, would hit a lower limit.
  - The rate rule starts in **count** mode for the first two weeks, to see real traffic, then switches to block. That switch is a context value, `wafRateBlock`.
- **Until the domain exists (decided: test with the load-balancer endpoint):**
  - Cognito sign-in on a load balancer requires HTTPS with a certificate. ACM won't issue one for the load balancer's own `*.elb.amazonaws.com` name.
  - So the first deploy runs in two steps (my call).
  - **Step 1:** CDK creates the load balancer with only the port-80 listener, which returns a fixed `503 Not ready` and never forwards to the app.
  - **Step 2:** `scripts/self-signed-cert.sh` creates a self-signed certificate for the load balancer's DNS name and imports it into ACM. Its ARN is set as the CDK context value `certificateArn`, and the next deploy adds the HTTPS listener and the Cognito callback URL `https://<lb-dns>/oauth2/idpresponse`.
  - Browsers show a certificate warning until the domain arrives.
- **When the domain arrives:**
  - set the context values `domainName`, plus `hostedZoneId` if the zone is in Route 53;
  - CDK then creates an ACM certificate (DNS-validated automatically in Route 53, or by one record added by hand), the alias record and the callback URL;
  - the self-signed certificate is deleted.

### 5.5 Logs and alarms

- **Logs:** each service writes to its own CloudWatch Logs group, kept 30 days.
- **Alarms:** a small set of operational alarms on DB Ops itself, to an SNS topic `dbops-ops-alerts` (my call):
  - an unhealthy target on the load balancer;
  - a running task count below desired for any service;
  - RDS CPU above 80% or free storage below 20%;
  - load balancer 5xx above 5% for 5 minutes.
- These are separate from the managed databases' `dbops-*` alarms. Their names start `dbopsapp-`, so health-analytics' reconciler (which owns `dbops-*`) never touches them.

## 6. The pipeline

**Shape (my call, from the builder check):** a plain **CodePipeline V2**, defined in CDK (`DbOpsPipeline`). It does not use the CDK Pipelines library: that library always self-updates *before* any approval stage, so a commit could change or remove the approval without anyone approving it. Here, every deploy, including the pipeline's own update, happens after the approval. The pipeline is still self-updating; its update simply sits behind the approval.

**Source:** GitHub `mailmelakhan/dbops-agentic-system` through a CodeConnections connection, created by CDK and authorised once in the console.

| # | Stage | What happens |
|---|---|---|
| 1 | **Source** | A push to `main` triggers the run |
| 2 | **Test** | CodeBuild: `uv sync`, `uv run ruff check .`, `uv run pytest -q` (Postgres-backed tests against a Postgres service container in the build), and the CDK assertion tests (§9). A failure stops the run |
| 3 | **Build** | CodeBuild: build the four images and push them to the per-service ECR repositories (in `DbOpsEcr`), tagged with the commit SHA. ECR scanning is on, tags are immutable, and the last 20 images are kept. It then runs `cdk diff -c imageTag=<sha>` against every stack and saves the output as an artifact |
| 4 | **Approve** | Manual approval. The message shows the commit, its author and message, and a link to the saved `cdk diff` |
| 5 | **Still latest?** | CodeBuild compares the run's commit with the current head of `main` (`git ls-remote`). If a newer commit exists, the run fails with "superseded by <sha>", so approving an old run never deploys stale code (§6.1) |
| 6 | **Deploy infrastructure** | CodeBuild: `cdk deploy --all -c imageTag=<sha> --require-approval never`, including `DbOpsPipeline` itself. The services' `desiredCount` and deployment settings are unchanged; task definitions are registered with the new image but services keep the old revision until stage 8 (see "Ordering") |
| 7 | **Migrate** | CodeBuild runs `dbops-migrate` as a one-off Fargate task (the agent-api image at the new tag, its own task definition `dbops-migrate`) and waits for exit code 0. On failure the run stops before any service rolls |
| 8 | **Deploy services** | CodeBuild runs `aws ecs update-service --task-definition <new revision>` for each service and waits for steady state. The executor goes last |
| 9 | **Smoke** | CodeBuild calls each service's `/healthz` through Service Connect from a task in the VPC, and checks that the load balancer answers `/` with a redirect to Cognito. A failure marks the run failed and alerts `dbops-ops-alerts` |

**Ordering (my call).** CloudFormation manages task definitions but not which revision each service runs:
- the services' `taskDefinition` is set to ignore changes after creation (an escape hatch, or a custom resource the builder chooses);
- stage 8 rolls each service to the new revision.

This keeps migrations ahead of the new code. The schema has only ever changed additively; a non-additive migration needs its own runbook.

**First deploy.** The ECR repositories must exist before the first image push, so they live in their own stack, `DbOpsEcr`. The operator deploys it, together with `DbOpsPipeline`, once from a laptop (§8). From then on the pipeline deploys everything.

### 6.1 Concurrency

The pipeline runs in `QUEUED` mode (my call):
- runs go through the stages in commit order;
- a run waiting for approval holds the Approve stage, and newer runs queue behind it.

What the approver sees:
- If they approve a run that is no longer the latest, stage 5 fails it, and the next queued run (a newer commit) comes up for approval.
- Two runs never migrate or deploy at the same time.
- An approval left pending expires after 7 days (the CodePipeline default) and fails that run.

## 7. Cost (rough, us-east-1, monthly)

| Item | Approx. |
|---|---|
| RDS `db.t4g.medium` Multi-AZ + 50 GB | ~$110 |
| Fargate: 5 tasks at the sizes above | ~$90 |
| NAT gateway + VPC endpoints | existing VPC: none (NAT data charges are on the existing gateway) |
| Load balancer + WAF | ~$35 |
| CloudWatch Logs, Secrets Manager, ECR, CodePipeline/CodeBuild | ~$20 |
| **Total** | **≈ $255 / month**, before LLM and AWS-API usage |

## 8. One-time operator steps (documented in the README)

1. `cdk bootstrap` the account and home region.
2. `cdk deploy DbOpsEcr DbOpsPipeline` once from a laptop. After that, the pipeline deploys everything, itself included, after approval.
3. Authorise the GitHub connection in the console.
4. Put the LLM key in `dbops/llm-api-key`.
5. Deploy `infra/health-alerts.yaml` per managed region, as the README already says, and set its outputs as CDK context values.
6. After the first deploy, run `scripts/self-signed-cert.sh`, set `certificateArn`, and push (§5.4).
7. Run `scripts/bootstrap-admin.sh <username> <email>` (login design §5.6).
8. Subscribe to `dbops-ops-alerts`.

## 9. Testing

- **CDK assertion tests** in `infra/tests`, run in the pipeline's Test stage:
  - no `dbops:managed` tag on the RDS instance;
  - only the load balancer is in public subnets, and only it has an internet-facing security group rule;
  - the executor service has desired count 1, `maximumPercent` 100 and `minimumHealthyPercent` 0;
  - every task role matches its policy file;
  - secrets are injected as ECS secrets, never as plain environment values;
  - the HTTPS listener's default action is `authenticate-cognito` when a certificate is set, and the port-80 listener never forwards to the app;
  - the pipeline is in `QUEUED` mode, and its stage order is exactly Source, Test, Build, Approve, Still latest?, Deploy infrastructure, Migrate, Deploy services, Smoke;
  - no deploy action, including the pipeline's own update, comes before Approve;
  - every service has the circuit breaker with rollback on.
- **App code tests** for the two small code changes:
  - the executor singleton lock: a second process holds no workers and reports 503; it takes over when the first one's connection ends;
  - `DB_*` variables build the same URL as `DATABASE_URL`; `DATABASE_URL` wins when both are set; a missing piece gives a clear startup error.
- **The "Still latest?" check:** a unit test of the script with a fake `git ls-remote` (same commit passes, a newer head fails).
- **`cdk synth` passes** with and without `certificateArn` and `domainName`.
- **Manual first-deploy checklist**, run once and recorded in the README:
  - sign in with MFA;
  - the fleet panel loads;
  - chat answers;
  - an admin adds and disables a user, and that user loses access on their next action;
  - the executor runs a restore test on a tagged test database.

## 10. Dependencies and order

- The **login code** (login design) must be merged before the first public deploy. Without `AUTH_MODE=cognito` the services would trust headers. Until then, the HTTPS listener is not created, or stays behind the `503 Not ready` default.
- **Two small code changes** ship with this work: the executor singleton lock (§5.2) and `DB_*` database settings (§5.2). They must be merged before the first deploy.
- The **slow-queries branch** (part 5) adds `pi:ListAvailableResourceMetrics` to health-analytics' policy. Because task roles are loaded from the policy files, whatever is on `main` is what gets deployed.

## 11. Left to the builder

- **Layout:** the CDK construct structure, and how services are kept on their current task-definition revision until stage 8 (an escape hatch or a custom resource).
- **Lambdas:** the exact `/logout` Lambda, and the smoke task's implementation.
- **Values:** exact WAF rule versions, alarm thresholds within §5.5, and CodeBuild image and compute size.
- **Versions:** pin CDK v2 and `aws-cdk-lib` to a current version.

## 12. Out of scope

- Staging, multi-account, custom domain wiring beyond §5.4's switch, autoscaling, DR.
