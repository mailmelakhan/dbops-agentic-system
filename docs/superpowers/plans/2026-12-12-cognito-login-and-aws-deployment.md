# Cognito login and AWS deployment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace `users.yaml` with Cognito login (MFA, a revocation list, and an admin page) in AWS, and deploy DB Ops to the existing VPC with a CDK-defined CodePipeline that gates every deploy on a manual approval.

**Architecture:**
- **Shared auth.** A new `dbops_core.auth` gives every service the same token verification (Cognito JWKS, claims, groups) and revocation check. `CallerDep` switches on `AUTH_MODE`, and in `local` mode today's header identity is unchanged.
- **Admin.** The executor gains `/admin/users*`, backed by a `UserDirectory` (Cognito in AWS, a fake in tests).
- **Frontend.** In `cognito` mode the frontend forwards the token the load balancer put on the tab's opening request.
- **Infrastructure.** A CDK (Python) app in `infra/` imports the existing VPC and defines ECR, RDS, Cognito, the ECS services, the load balancer with WAF, and a plain CodePipeline V2.

**Tech Stack:**
- Python 3.12, FastAPI, Streamlit 1.67, SQLAlchemy Core, Alembic.
- `PyJWT[crypto]` for token checks; boto3 `cognito-idp` for user admin.
- AWS CDK v2 (Python), CodePipeline V2, CodeBuild, ECS Fargate with Service Connect.
- uv workspace, pytest.

**Specs:**
- `docs/superpowers/specs/2026-12-12-cognito-login-design.md` (the "login design"). Read it first.
- `docs/superpowers/specs/2026-12-12-aws-deployment-design.md` (the "deployment design").

Where they conflict, the later sections of the deployment design win.

## Global Constraints

**Repo conventions (unchanged)**
- `uv run pytest -q` and `uv run ruff check .` are green after every task, and ruff line length is 120.
- SQLAlchemy is Core only; JSON columns use `dbops_core.schema.JSONType`; timestamps are UTC-aware through `dbops_core.db.iso`.
- Errors use `ApiProblem` and the body `{"error": {"code", "message"}}`.
- Stage files by explicit path only. No test calls AWS.
- **The local stack stays as it is.** `AUTH_MODE` defaults to `local`. In local mode, behaviour, compose and every existing test stay as they are, with `users.yaml` and the service token plus `X-DBOps-User`.

**Cognito token rules**
- **Verification:**
  - RS256 against `https://cognito-idp.<COGNITO_REGION>.amazonaws.com/<COGNITO_USER_POOL_ID>/.well-known/jwks.json`;
  - `iss` must equal `https://cognito-idp.<region>.amazonaws.com/<pool>`;
  - `token_use == "access"` and `client_id == COGNITO_APP_CLIENT_ID`;
  - `exp` is checked with 30 s leeway.
- **Identity:** the username comes from the `username` claim.
- **Role:** `cognito:groups` must contain exactly one of `READ`, `SAFE-WRITE`, `PRIVILEGED`; otherwise `403 forbidden` with the message "Your account has no role, or more than one. Ask a DB Ops admin."
- **Failures:**
  - Any verification failure gives `401 unauthenticated`, without saying which check failed. The log says which.
  - When JWKS can't be fetched, the service returns `503 auth_unavailable`.
- **Revocation:** a token whose `iat` is at or before `auth_revocations.revoked_at` for its username gives `401`.
  - Each service caches the table and refreshes it every **10 s**.
  - After **60 s** without a successful refresh, every bearer request gets `503 auth_unavailable`.
- **`AUTH_MODE=cognito` requires** `COGNITO_USER_POOL_ID`, `COGNITO_APP_CLIENT_ID` and `COGNITO_REGION`. A service missing any of them fails at startup with a message naming the variable.

**Who may call what, in cognito mode**
- **Executor and agent-api:** bearer only. The service-token scheme is rejected.
- **health-analytics:** bearer, or `X-DBOps-Internal-Token` (`DBOPS_INTERNAL_TOKEN`) together with `X-DBOps-User` and `X-DBOps-Role`.
  - Only agent-api sends the internal token.
  - `X-DBOps-User` is ignored whenever a bearer token is present.
- **The frontend** never receives `DBOPS_SERVICE_TOKEN` or `DBOPS_INTERNAL_TOKEN` in cognito mode.

**Admin rules**
- Every `/admin/users*` endpoint requires PRIVILEGED.
- **Usernames** match `^[a-z0-9._-]{3,32}$`.
- **Errors:** `409 self_change` (an admin changing their own role, or disabling themselves), `409 last_admin` (removing the last enabled PRIVILEGED user), `409 exists` (username or email already taken).
- **Revocation first:** disable and role change write the revocation row **before** the Cognito call.
- **Audit:** every action writes one audit row with `tool="users"`, an empty `database`, and action `user.created | user.role_changed | user.disabled | user.enabled | user.password_reset | user.mfa_reset | user.invite_resent`. The detail never contains a password or code.
- **Role change order:** add the new group, remove the old one, then `AdminUserGlobalSignOut`. A failure part-way leaves the user with two groups, which fails closed with a 403.
- **Cognito actions:** the executor's grant is exactly `AdminCreateUser`, `AdminAddUserToGroup`, `AdminRemoveUserFromGroup`, `AdminUserGlobalSignOut`, `AdminDisableUser`, `AdminEnableUser`, `AdminResetUserPassword`, `AdminDeleteSoftwareToken`, `ListUsers`, `ListUsersInGroup`, `AdminGetUser` and `AdminListGroupsForUser`, on the pool ARN only.

**Deployment values**
- **Cognito user pool:** MFA required, TOTP only, no self sign-up, email a required attribute. App client: authorization-code flow with a secret, scopes `openid email profile`, access, ID and refresh tokens all **12 h**.
- **Load balancer:** session timeout 12 h; idle timeout 300 s; stickiness on for the frontend target group; port 80 only redirects to 443, or, before a certificate exists, returns a fixed `503 Not ready`.
- **WAF:** AWS managed rules Common, KnownBadInputs and IpReputation, plus a rate rule of 2,000 requests per 5 min per IP, in count mode unless the context value `wafRateBlock=true`.
- **ECS tasks:**
  - frontend: 2 tasks, 0.5 vCPU / 1 GB;
  - agent-api: 1 task, 1 vCPU / 2 GB;
  - executor: exactly 1 task, 0.5 vCPU / 1 GB, `minimumHealthyPercent=0`, `maximumPercent=100`;
  - health-analytics: 1 task, 0.5 vCPU / 1 GB;
  - every service has the circuit breaker with rollback on.
- **RDS:** PostgreSQL 16, `db.t4g.medium`, Multi-AZ, encrypted, 7-day backups, deletion protection, `RemovalPolicy.SNAPSHOT`, **no `dbops:managed` tag**, and password rotation off.
- **ECR:** repositories `dbops/frontend`, `dbops/agent-api`, `dbops/executor` and `dbops/health-analytics`, with immutable tags, scan on push and the last 20 images kept.
- **Logs and alarms:** log groups keep 30 days. Ops alarms are named `dbopsapp-*` and notify the topic `dbops-ops-alerts`.
- **Pipeline:**
  - stage order exactly Source, Test, Build, Approve, StillLatest, DeployInfra, Migrate, DeployServices, Smoke;
  - mode `QUEUED`;
  - nothing deploys before Approve;
  - the GitHub repo is `mailmelakhan/dbops-agentic-system`, branch `main`.
- **CDK context keys:**
  - network: `vpcId`, `publicSubnetIds`, `appSubnetIds`, `dbSubnetIds` (optional), `createVpcEndpoints` (default false);
  - images and certificates: `imageTag`, `certificateArn` (optional), `domainName` (optional), `hostedZoneId` (optional);
  - services: `dbopsAwsRegions`, `llmModel`, `healthAlertsQueueUrls`, `healthAlertsTopicArn`;
  - WAF: `wafRateBlock`.

## Review Focus

1. **A user disabled while their tab is open.** Their next action shows "Your session has ended" and gets nothing else. Pinned in Task 3 (`test_revoked_token_401_after_refresh`) and Task 7 (`test_401_shows_session_ended`).
2. **The JWKS endpoint unreachable when a service starts or later.** The service still starts, and bearer requests get `503 auth_unavailable`, never a crash or a 500. Pinned in Task 1 (`test_jwks_unreachable_is_auth_unavailable`).
3. **A Cognito call failing part-way through an admin action.** The admin sees the error, the user never has more access than before, and a retry finishes the change. Pinned in Task 5 (`test_role_change_partial_failure_fails_closed`).
4. **A newer commit pushed while an older run waits for approval.** Approving the old run deploys nothing. Pinned in Task 15 (`test_still_latest_fails_when_head_moved`).
5. **A database connection drop under the executor.** Workers stop, and they resume only after the lock is held again. Two executors never run workers together. Pinned in Task 9 (`test_lock_lost_stops_workers`).

---

### Task 1: Token verification and the revocation cache (`dbops_core.auth`)

**Files:**
- Create: `libs/dbops_core/src/dbops_core/auth.py`
- Modify: `libs/dbops_core/pyproject.toml` (add `PyJWT[crypto]>=2.9`), `uv.lock`
- Create: `libs/dbops_core/tests/dbops_core_testing/fake_jwt.py` (test signer + JWKS)
- Test: `libs/dbops_core/tests/test_auth.py`

**Interfaces:**
- Produces:
  - `AuthConfig(mode: Literal["local","cognito"], pool_id: str | None, client_id: str | None, region: str | None, internal_token: str | None)` with `AuthConfig.from_env(env) -> AuthConfig`. It raises `RuntimeError` naming the missing variable in cognito mode.
  - `class AuthUnavailable(Exception)`.
  - `VerifiedToken(username: str, role: Role, issued_at: datetime)`.
  - `class TokenVerifier`, built as `__init__(self, cfg: AuthConfig, fetch_jwks: Callable[[], dict] | None = None, clock=...)`.
    - `verify(token: str) -> VerifiedToken` raises `ApiProblem(401, "unauthenticated", ...)`, `ApiProblem(403, "forbidden", <exact message>)`, or `AuthUnavailable`.
    - The JWKS is cached, and re-fetched once on an unknown `kid`.
  - `class RevocationCache(engine, refresh_s=10, stale_after_s=60, clock=...)`.
    - `is_revoked(username: str, issued_at: datetime) -> bool` refreshes when due, and raises `AuthUnavailable` once it is stale.
    - The reader is `revocations.load_all` from Task 2 (inject it as `load: Callable[[sa.Connection], dict[str, datetime]]` so this task doesn't depend on Task 2).
  - Test helper: `FakeIssuer(pool_id, client_id, region)` with `token(username, groups, *, iat=None, exp_in=3600, token_use="access", client_id=None, kid=None) -> str` and `jwks() -> dict`.

- [ ] **Step 1: Write the failing tests:**

```python
def test_valid_token(): assert v.verify(iss.token("lakhan", ["PRIVILEGED"])) == VerifiedToken("lakhan", Role.PRIVILEGED, ANY)
@pytest.mark.parametrize("kw", [{"exp_in": -60}, {"token_use": "id"}, {"client_id": "other"}])
def test_bad_claims_401(kw): ...                      # ApiProblem 401 "unauthenticated"
def test_wrong_issuer_401(): ...
def test_leeway_30s(): ...                            # exp_in=-20 passes, -40 fails
@pytest.mark.parametrize("groups", [[], ["READ", "PRIVILEGED"], ["admins"]])
def test_role_groups_403(groups): ...                 # exact message from Global Constraints
def test_unknown_kid_refetches_once(): ...            # fetch_jwks called twice, then 401
def test_jwks_unreachable_is_auth_unavailable(): ...  # Review Focus 2: fetch raises -> AuthUnavailable
def test_from_env_requires_cognito_vars(): ...        # each missing var named
def test_revocation_cache_refresh_and_stale(): ...    # revoked after refresh; AuthUnavailable after 60 s of failed loads
def test_iat_equal_to_revoked_at_is_revoked(): ...
```

- [ ] **Step 2: Run the tests.** Run `uv run pytest libs/dbops_core/tests/test_auth.py -q`. Expected: FAIL (ImportError).
- [ ] **Step 3: Implement** with `jwt.PyJWKSet`/`jwt.decode(..., algorithms=["RS256"], leeway=30, issuer=...)`. Check `client_id` and `token_use` by hand, because access tokens carry no `aud`.
- [ ] **Step 4: Run the tests.** Expected: PASS. Then run the full suite.
- [ ] **Step 5: Commit.** `git commit -m "feat(core): Cognito token verification and revocation cache"`.

---

### Task 2: Revocation table and its repository

**Files:**
- Modify: `libs/dbops_core/src/dbops_core/schema.py`
- Create: `libs/dbops_core/src/dbops_core/migrations/versions/0005_auth.py` (`down_revision="0004"`)
- Create: `libs/dbops_core/src/dbops_core/revocations.py`
- Test: `libs/dbops_core/tests/test_revocations.py`, `libs/dbops_core/tests/test_migrations.py`

**Interfaces:**
- Produces:
  - the table `auth_revocations(username String PK, revoked_at TS not null, reason String not null)`;
  - `revoke(conn, username: str, reason: str, now: datetime) -> None`, an upsert that sets `revoked_at` and `reason`, overwriting older values;
  - `load_all(conn) -> dict[str, datetime]` with UTC-aware values.

- [ ] **Step 1: Write the failing tests:** `test_auth_revocations_table_exists` (columns and primary key), `test_revoke_inserts_then_overwrites`, `test_load_all_utc_aware` (sqlite returns naive timestamps, and the loader normalises them).
- [ ] **Step 2: Run the tests.** Run `uv run pytest libs/dbops_core/tests/test_revocations.py libs/dbops_core/tests/test_migrations.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Write the migration and the schema entry, and use a dialect-specific upsert as `slowq_store` does.
- [ ] **Step 4: Run the tests.** Expected: PASS. Then run the full suite.
- [ ] **Step 5: Commit.** `git commit -m "feat(core): auth_revocations table"`.

---

### Task 3: `CallerDep` in both modes, wired into the three services

**Files:**
- Modify: `libs/dbops_core/src/dbops_core/identity.py`
- Modify: `services/agent_api/src/agent_api/{settings.py,app.py}`, `services/executor/src/executor/{settings.py,app.py}`, `services/health_analytics/src/health_analytics/{settings.py,app.py}`
- Modify: `contracts/agent-api.yaml`, `contracts/executor.yaml`, `contracts/health-analytics.yaml`: add security schemes `bearer` (http/bearer/JWT) and `internalToken` (apiKey header `X-DBOps-Internal-Token`) plus `dbopsRole` (apiKey header `X-DBOps-Role`), operation-level alternatives per Global Constraints, and `403 forbidden` / `503 auth_unavailable` responses. Keep `mock_backend` route coverage green.
- Test: `libs/dbops_core/tests/test_identity_modes.py`, and one wiring test per service (`services/*/tests/test_auth_wiring.py`)

**Interfaces:**
- Consumes: Task 1 `AuthConfig`, `TokenVerifier`, `RevocationCache`, `AuthUnavailable`; Task 2 `revocations.load_all`.
- Produces:
  - `install_auth(app, cfg: AuthConfig, *, engine, users_file: Path | None, service_token: str | None, accept_internal: bool) -> None`. It sets `app.state.auth`, and services call it in `create_app` in place of setting `roles` and `service_token`.
  - `get_caller(request) -> Caller` keeps its signature and dispatches on `app.state.auth.mode`. It maps `AuthUnavailable` to `ApiProblem(503, "auth_unavailable", "Sign-in can't be checked right now")`.
  - `CallerDep` is unchanged for routes.
  - Each service's settings gain `auth: AuthConfig`, built with `AuthConfig.from_env(env)`.
  - In cognito mode `users_file` is not read.

- [ ] **Step 1: Write the failing tests:**

```python
def test_local_mode_unchanged(client_local): ...                 # existing header + token works
def test_cognito_bearer_ok(client_cognito, issuer): ...           # role from token
def test_cognito_rejects_service_token_on_executor_and_agent(): ...
def test_health_accepts_internal_token_with_role(): ...           # X-DBOps-Internal-Token + User + Role
def test_health_rejects_role_header_without_internal_token(): ...
def test_user_header_ignored_with_bearer(): ...                   # X-DBOps-User: someone-else -> caller is token user
def test_revoked_token_401_after_refresh(): ...                   # Review Focus 1
def test_auth_unavailable_503(): ...
def test_cognito_missing_env_fails_startup(): ...                 # per service build_from_env
```

- [ ] **Step 2: Run the tests.** Run `uv run pytest libs/dbops_core/tests/test_identity_modes.py services -q -k auth`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite.** Expected: PASS, with the existing tests untouched.
- [ ] **Step 5: Commit.** `git commit -m "feat: AUTH_MODE=cognito with bearer verification and revocation in every service"`.

---

### Task 4: agent-api → health-analytics internal path

**Files:**
- Modify: `services/agent_api/src/agent_api/health_client.py`, `services/agent_api/src/agent_api/tools.py`, `services/agent_api/src/agent_api/runner.py` (pass the `Caller`)
- Test: `services/agent_api/tests/test_health_tool.py`

**Interfaces:**
- Consumes: `AuthConfig.internal_token` and `mode`.
- Produces:
  - `HealthClient(base_url, *, auth: AuthConfig, service_token: str | None, transport=None)`.
  - Every method takes `caller: Caller` instead of `username: str`.
  - **Local mode** sends `X-DBOps-Service-Token` and `X-DBOps-User`.
  - **Cognito mode** sends `X-DBOps-Internal-Token`, `X-DBOps-User` and `X-DBOps-Role`.

- [ ] **Step 1: Write the failing tests:** `test_local_headers_unchanged`, `test_cognito_sends_internal_token_user_and_role`, `test_cognito_never_sends_service_token`.
- [ ] **Step 2: Run the tests.** Run `uv run pytest services/agent_api/tests/test_health_tool.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent-api): internal token path to health-analytics in cognito mode"`.

---

### Task 5: User directory and admin service logic (executor)

**Files:**
- Create: `services/executor/src/executor/users.py` (protocol, Cognito implementation, service logic)
- Create: `libs/dbops_core/tests/dbops_core_testing/fake_cognito.py` (`FakeCognito`, which records calls and can fail on the nth call)
- Test: `services/executor/tests/test_users.py`

**Interfaces:**
- Consumes: Task 2 `revoke`; `dbops_core.audit.write_audit`.
- Produces:
  - `AdminUser(username, email, role: Role | None, status: Literal["enabled","disabled","must_change_password"], mfa_enabled: bool, created_at: datetime)`.
  - `class CognitoDirectory`, built as `__init__(self, client, pool_id)`, wrapping exactly the Cognito actions in Global Constraints.
  - `class UserAdmin`, built as `__init__(self, directory, engine, clock)`, with these methods, each taking `actor: Caller` and raising `ApiProblem` for the 409s:
    - `list() -> list[AdminUser]`;
    - `create(actor, username, email, role)`;
    - `change_role(actor, username, role)`;
    - `disable(actor, username)` and `enable(actor, username)`;
    - `reset_password(actor, username)`, `reset_mfa(actor, username)` and `resend_invite(actor, username)`.
- Rules come from Global Constraints. "Last admin" means the count of **enabled** members of `PRIVILEGED`, from `ListUsersInGroup` plus each member's status.

- [ ] **Step 1: Write the failing tests:**
  - one test per action, checking the Cognito calls in order and the audit row;
  - `test_self_change_409` (role and disable);
  - `test_last_admin_409`;
  - `test_exists_409`;
  - `test_username_pattern_400`;
  - `test_revocation_written_before_cognito` (FakeCognito fails on the first call, and the revocation row still exists);
  - `test_role_change_partial_failure_fails_closed` (Review Focus 3: the remove fails after the add, the user is in two groups, `ApiProblem 502 directory_error` is raised, and a retry completes it);
  - `test_audit_detail_has_no_secrets`;
  - `test_reset_mfa_uses_delete_software_token`.
- [ ] **Step 2: Run the tests.** Run `uv run pytest services/executor/tests/test_users.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Map Cognito `ClientError` to `ApiProblem(502, "directory_error", <readable message>)`.
- [ ] **Step 4: Run the tests.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(executor): Cognito user directory and admin rules"`.

---

### Task 6: Admin endpoints, contract and mock

**Files:**
- Modify: `services/executor/src/executor/routes.py` (or create `admin_routes.py` and include it), `services/executor/src/executor/{app.py,main.py}` (build `CognitoDirectory` from `boto3.client("cognito-idp")` in cognito mode; in local mode `/admin/users` returns `users.yaml` read-only, and every mutation returns `409 local_mode`)
- Modify: `contracts/executor.yaml` (the 8 endpoints and `AdminUser`, per login design §6, plus `409 local_mode`)
- Modify: `mock_backend/src/mock_backend/routes_executor.py`, `seed.py` (in-memory users)
- Modify: `services/executor/iam-policy.json`: **not changed**. Cognito actions are added by CDK on the pool ARN (Task 13); update `test_iam_policy.py` only if it scans for `cognito-idp` calls.
- Test: `services/executor/tests/test_admin_routes.py`, `mock_backend/tests/test_admin_users.py`

**Interfaces:**
- Consumes: Task 5 `UserAdmin`.
- Produces: the routes `GET/POST /admin/users` and `POST /admin/users/{username}/{role|disable|enable|reset-password|reset-mfa|resend-invite}`, all PRIVILEGED-only, contract-checked.

- [ ] **Step 1: Write the failing tests:** `test_non_privileged_403`, one contract-checked happy path per route, `test_local_mode_lists_users_yaml_readonly`, `test_mock_admin_routes_conform`.
- [ ] **Step 2: Run the tests.** Run `uv run pytest services/executor/tests/test_admin_routes.py mock_backend/tests -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite.** Expected: PASS, including the route-coverage test.
- [ ] **Step 5: Commit.** `git commit -m "feat(executor): /admin/users endpoints, contract and mock"`.

---

### Task 7: Frontend in cognito mode

**Files:**
- Modify: `frontend/src/dbops_frontend/config.py` (`auth_mode`, Cognito IDs), `frontend/app.py`, `frontend/src/dbops_frontend/clients.py`, `frontend/src/dbops_frontend/api/base.py` (bearer headers), `frontend/src/dbops_frontend/views/common.py` (logout), `frontend/pyproject.toml` (depends on `dbops-core` for `TokenVerifier`), `frontend/Dockerfile` (also copy `libs/dbops_core/` and install it, as the service Dockerfiles do)
- Create: `frontend/src/dbops_frontend/session.py`
- Test: `frontend/tests/test_cognito_session.py`

**Interfaces:**
- Consumes: Task 1 `TokenVerifier`, `VerifiedToken`.
- Produces:
  - `current_identity() -> SessionIdentity | None`, where `SessionIdentity(username, display_name, role, token)`.
    - In cognito mode it reads `st.context.headers["x-amzn-oidc-accesstoken"]` once per session, verifies it, and stores it in `st.session_state["identity"]`.
    - In local mode it returns the logged-in `User`, with `token=None`.
  - `ApiClient` gains `bearer: str | None`. When set it sends `Authorization: Bearer …` and no service-token or user headers.
  - `SessionEnded` is raised by the clients on a 401 in cognito mode.
  - `session_ended_screen()` shows "Your session has ended" and a **Sign in again** link to `/`.
  - Logout in cognito mode is a link to `/logout`.

- [ ] **Step 1: Write the failing tests** (AppTest with patched `st.context.headers` and a `FakeIssuer` token):
  - `test_no_login_form_in_cognito_mode`;
  - `test_bearer_forwarded_no_service_token`;
  - `test_expired_token_shows_session_ended`;
  - `test_401_shows_session_ended` (Review Focus 1);
  - `test_logout_links_to_logout_path`;
  - `test_local_mode_login_unchanged`.
- [ ] **Step 2: Run the tests.** Run `uv run pytest frontend/tests/test_cognito_session.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(frontend): cognito mode: token from the load balancer, bearer calls, session-ended screen"`.

---

### Task 8: Frontend Users page

**Files:**
- Create: `frontend/src/dbops_frontend/views/users.py`
- Modify: `frontend/src/dbops_frontend/api/executor.py` (admin methods), `frontend/src/dbops_frontend/navigation.py` (page `users`, 👥, `url_path="users"`, after audit, PRIVILEGED only), `frontend/tests/test_architecture.py` (the Users view may use the executor client, like Approvals)
- Test: `frontend/tests/test_users_view.py`

**Interfaces:**
- Consumes: Task 6 routes, through `ExecutorApi.list_users()`, `create_user(username, email, role)`, `change_role(username, role)`, `disable_user`, `enable_user`, `reset_password`, `reset_mfa`, `resend_invite`.

- [ ] **Step 1: Write the failing tests:**
  - `test_page_hidden_for_non_privileged`;
  - `test_table_columns` (username, email, role, status, MFA, created);
  - `test_add_user_flow`;
  - `test_confirm_dialog_repeats_user_and_action`;
  - `test_self_row_has_no_disable_or_role_controls`;
  - `test_409_last_admin_shown_plainly`;
  - `test_local_mode_readonly_notice`.
- [ ] **Step 2: Run the tests.** Run `uv run pytest frontend/tests/test_users_view.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Use only built-in controls, and never colour as the only signal (part 1 §8.2).
- [ ] **Step 4: Run the full suite.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(frontend): Users admin page"`.

---

### Task 9: Executor singleton lock

**Files:**
- Create: `services/executor/src/executor/singleton.py`
- Modify: `services/executor/src/executor/app.py` (start workers only while holding the lock; `/healthz` returns 503 without it)
- Test: `services/executor/tests/test_singleton_postgres.py` (skipped without `DBOPS_TEST_PG_URL`), `services/executor/tests/test_singleton.py` (sqlite: the lock always succeeds, as `cycle_lock` does)

**Interfaces:**
- Produces: `class SingletonLock`, built as `__init__(self, engine, name="dbops-executor-singleton", retry_s=5)`.
  - `run(self, on_acquired: Callable[[], None], on_lost: Callable[[], None], stop: threading.Event) -> None` holds `pg_try_advisory_lock(hashtext(name))` on a dedicated connection.
  - It checks the connection every `retry_s` with `SELECT 1`.
  - On any error it calls `on_lost`, closes the connection and retries.

- [ ] **Step 1: Write the failing tests:**
  - `test_second_executor_waits_and_reports_503`;
  - `test_takes_over_when_first_closes`;
  - `test_lock_lost_stops_workers` (Review Focus 5: the holding connection is terminated with `pg_terminate_backend`, the workers stop, and they restart after re-acquiring).
- [ ] **Step 2: Run the tests.** Run `DBOPS_TEST_PG_URL=... uv run pytest services/executor/tests/test_singleton_postgres.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite,** with and without `DBOPS_TEST_PG_URL`. Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(executor): Postgres singleton lock so only one executor runs workers"`.

---

### Task 10: Database settings from parts, and config baked into images

**Files:**
- Modify: `libs/dbops_core/src/dbops_core/db.py` (`database_url_from_env`), `libs/dbops_core/src/dbops_core/migrate.py`, `services/*/src/*/settings.py` (use it)
- Modify: `services/health_analytics/Dockerfile` (`COPY config/health.yaml /config/health.yaml`), `services/agent_api/Dockerfile` (`COPY services/agent_api/prices.yaml /config/prices.yaml`)
- Test: `libs/dbops_core/tests/test_db.py`

**Interfaces:**
- Produces: `database_url_from_env(env: Mapping[str, str]) -> str`.
  - `DATABASE_URL` wins when it is set.
  - Otherwise it builds `postgresql+psycopg://{quote(DB_USER)}:{quote(DB_PASSWORD)}@{DB_HOST}:{DB_PORT or 5432}/{DB_NAME}`.
  - It raises `RuntimeError` naming the missing parts.

- [ ] **Step 1: Write the failing tests:** `test_url_wins`, `test_built_from_parts_quotes_password` (a password containing `@:/`), `test_missing_part_named`, `test_migrate_uses_parts` (`main()` with only the `DB_*` variables set reaches `upgrade`).
- [ ] **Step 2: Run the tests.** Run `uv run pytest libs/dbops_core/tests/test_db.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Compose keeps `DATABASE_URL`.
- [ ] **Step 4: Run the full suite.** Expected: PASS. Then run `docker compose build` and expect success.
- [ ] **Step 5: Commit.** `git commit -m "feat: DB_* database settings; bake health.yaml and prices.yaml into images"`.

---

### Task 11: Operator scripts and README login section

**Files:**
- Create: `scripts/bootstrap-admin.sh <username> <email>` (`aws cognito-idp admin-create-user` + `admin-add-user-to-group --group-name PRIVILEGED`, with the pool ID from `$COGNITO_USER_POOL_ID`)
- Create: `scripts/revoke-user.sh <username>` (connects with `psql "$DATABASE_URL"` and runs the same upsert as `revocations.revoke`)
- Modify: `README.md` ("Login (AWS)" section: modes, roles, admin page, MFA, revocation, console-disable caveat, scripts)
- Test: `tests/test_scripts.py` (`bash -n` on both scripts; both print usage and exit 2 without arguments)

- [ ] **Step 1: Write the failing tests.**
- [ ] **Step 2: Run the tests.** Run `uv run pytest tests/test_scripts.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the tests.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat: bootstrap-admin and revoke-user scripts; README login section"`.

---

### Task 12: CDK app: context, network import, ECR and data stacks

**Files:**
- Create: `infra/app.py`, `infra/cdk.json`, `infra/dbops_infra/{__init__,context,network,ecr_stack,data_stack}.py`, `infra/tests/test_network.py`, `infra/tests/test_data.py`
- Modify: root `pyproject.toml` (workspace member `infra`; add `infra/tests` to `testpaths`), `infra/pyproject.toml` (`aws-cdk-lib` pinned to a current 2.x, `constructs`)

**Interfaces:**
- Produces:
  - `DbOpsContext.from_app(app) -> DbOpsContext`, a frozen dataclass of every context key in Global Constraints with its defaults. It raises `ValueError` naming any bad or missing key.
  - `import_network(scope, ctx) -> Network(vpc, public_subnets, app_subnets, db_subnets)`. It uses `Vpc.from_lookup(vpc_id=...)` and `Subnet.from_subnet_id`, and validates that each list spans at least 2 AZs. The checks that need routes use `ec2.describe_route_tables` through `infra/dbops_infra/checks.py`, called from `app.py` before synth, with a `--skip-network-checks` escape for tests.
  - `DbOpsEcr(stack)` exposes `repos: dict[str, ecr.Repository]` keyed `frontend|agent-api|executor|health-analytics`.
  - `DbOpsData(stack)` exposes `db: rds.DatabaseInstance`, `db_secret`, `db_sg`.

- [ ] **Step 1: Write the failing tests** (CDK `Template.from_stack` with a fake context and stubbed lookups):
  - `test_ecr_repos_immutable_scan_keep_20`;
  - `test_rds_spec` (engine 16, class, Multi-AZ, encrypted, backup 7, deletion protection, snapshot removal);
  - `test_rds_has_no_dbops_managed_tag`;
  - `test_db_sg_allows_5432_only_from_service_sgs`;
  - `test_context_missing_key_named`;
  - `test_network_checks` (a stubbed `describe_route_tables` reports a missing IGW route on a public subnet, a missing NAT route on an app subnet, and only one AZ, and each is reported clearly);
  - `test_no_vpc_endpoints_by_default`;
  - `test_vpc_endpoints_when_enabled`.
- [ ] **Step 2: Run the tests.** Run `uv run pytest infra/tests -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the tests.** Expected: PASS, and `cd infra && npx cdk synth -c ...` succeeds with a sample context file `infra/cdk.context.example.json`.
- [ ] **Step 5: Commit.** `git commit -m "feat(infra): CDK app, existing-VPC import with checks, ECR and RDS stacks"`.

---

### Task 13: Cognito stack and the ECS services

**Files:**
- Create: `infra/dbops_infra/{auth_stack,app_stack,services,policies}.py`, `infra/tests/test_auth_stack.py`, `infra/tests/test_services.py`

**Interfaces:**
- Consumes: Task 12 outputs; `services/*/iam-policy.json`.
- Produces:
  - `DbOpsAuth` exposes `pool`, `client`, `domain`. The groups are `READ`, `SAFE-WRITE` and `PRIVILEGED`; the callback URL is set from `certificateArn`/`domainName` by `DbOpsApp` through an `aws_cognito.CfnUserPoolClient` override.
  - `policy_document(service: str, ctx) -> iam.PolicyDocument` loads the JSON file and substitutes `HOME_REGION` and `ACCOUNT_ID`.
  - `DbOpsApp` (services part):
    - the cluster with a Service Connect namespace `dbops`;
    - four services with the Global Constraints sizes;
    - the `dbops-migrate` task definition (agent-api image, command `["dbops-migrate"]`);
    - task roles (executor plus the Cognito actions on `pool.user_pool_arn`; the frontend role empty);
    - secrets (`dbops/llm-api-key` imported by name, the `DBOPS_INTERNAL_TOKEN` generated, `DB_USER`/`DB_PASSWORD` from the RDS secret);
    - environment as in deployment design §5.2, with `AUTH_MODE=cognito`;
    - services kept on their current task-definition revision after creation (escape hatch removing `TaskDefinition` from the service's CloudFormation updates, or `ignore changes` via a custom resource; pick one and test it).

- [ ] **Step 1: Write the failing tests:**
  - `test_pool_mfa_required_totp_no_self_signup`;
  - `test_client_token_validity_12h_code_flow_secret`;
  - `test_executor_desired_1_min0_max100`;
  - `test_circuit_breaker_rollback_all`;
  - `test_task_role_matches_policy_file` (per service);
  - `test_only_executor_has_cognito_and_rds_writes`;
  - `test_no_star_actions`;
  - `test_cognito_actions_exact_on_pool_arn`;
  - `test_secrets_are_ecs_secrets_not_env`;
  - `test_frontend_gets_no_internal_or_service_token`;
  - `test_auth_mode_cognito_everywhere`;
  - `test_migrate_task_definition`;
  - `test_service_connect_names`;
  - `test_service_keeps_task_definition_on_update`;
  - `test_log_groups_30_days`.
- [ ] **Step 2: Run the tests.** Run `uv run pytest infra/tests -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the tests.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(infra): Cognito user pool and ECS services with per-service roles and secrets"`.

---

### Task 14: Load balancer, logout, WAF and alarms

**Files:**
- Create: `infra/dbops_infra/{edge,logout_lambda,alarms}.py`, `infra/lambda/logout/index.py`, `infra/tests/test_edge.py`, `infra/tests/test_logout_lambda.py`
- Create: `scripts/self-signed-cert.sh <lb-dns-name>` (openssl + `aws acm import-certificate`, prints the ARN)

**Interfaces:**
- Consumes: Task 13 frontend service and Cognito.
- Produces:
  - the load balancer in `public_subnets`;
  - **without `certificateArn`:** port 80 returns a fixed `503 Not ready` and there's no 443 listener;
  - **with it:** port 80 redirects to 443, and 443 runs `authenticate-cognito` then forwards to the frontend, with the `/logout` rule pointing at the Lambda;
  - with `domainName` (and `hostedZoneId`): an ACM DNS-validated certificate and an alias record;
  - the WAF web ACL;
  - the topic `dbops-ops-alerts` and alarms `dbopsapp-unhealthy-targets`, `dbopsapp-<service>-running-below-desired`, `dbopsapp-rds-cpu`, `dbopsapp-rds-free-storage`, `dbopsapp-alb-5xx`.
- The logout Lambda `handler(event, context)` returns 302 to `https://<cognito-domain>/logout?client_id=…&logout_uri=https://<host>/` with `Set-Cookie: AWSELBAuthSessionCookie-0=; Max-Age=-1; Path=/; Secure; HttpOnly`, and the same for `-1` through `-3`.

- [ ] **Step 1: Write the failing tests:**
  - `test_no_https_and_80_is_503_without_cert`;
  - `test_https_authenticate_cognito_with_cert`;
  - `test_80_redirects_with_cert`;
  - `test_stickiness_and_idle_timeout`;
  - `test_logout_rule_to_lambda`;
  - `test_logout_lambda_expires_cookies_and_redirects`;
  - `test_waf_rules_and_rate_count_mode`;
  - `test_waf_rate_block_when_context_true`;
  - `test_domain_creates_certificate_and_alias`;
  - `test_only_alb_public`;
  - `test_alarm_names_prefix_dbopsapp`;
  - `test_self_signed_script_syntax`.
- [ ] **Step 2: Run the tests.** Run `uv run pytest infra/tests -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the tests.** Expected: PASS. `cdk synth` succeeds with and without `certificateArn`/`domainName`.
- [ ] **Step 5: Commit.** `git commit -m "feat(infra): load balancer with Cognito sign-in, logout, WAF and ops alarms"`.

---

### Task 15: The pipeline

**Files:**
- Create: `infra/dbops_infra/pipeline_stack.py`, `infra/buildspecs/{test,build,still_latest,deploy_infra,migrate,deploy_services,smoke}.yml`, `infra/scripts/still_latest.sh`, `infra/scripts/run_migrate.sh`, `infra/scripts/deploy_services.sh`, `infra/scripts/smoke.sh`
- Test: `infra/tests/test_pipeline.py`, `infra/tests/test_pipeline_scripts.py`

**Interfaces:**
- Consumes: the Task 12–14 stacks; `DbOpsEcr.repos`.
- Produces:
  - `DbOpsPipeline`: CodePipeline V2, `QUEUED` mode, a CodeConnections source on `main`, and stages in exactly the Global Constraints order.
  - **Build** runs `docker build` and `push` for each service with tag `$CODEBUILD_RESOLVED_SOURCE_VERSION`, then `cdk diff -c imageTag=…` saved as an artifact. The Approve message links it.
  - **StillLatest** runs `still_latest.sh <run-sha>`: `git ls-remote https://github.com/mailmelakhan/dbops-agentic-system refs/heads/main`. It exits 1 with "superseded by <sha>" when the head differs.
  - **DeployInfra** runs `cdk deploy --all -c imageTag=<sha> --require-approval never`, including the pipeline stack.
  - **Migrate** runs `run_migrate.sh`: `aws ecs run-task` with the `dbops-migrate` definition in `appSubnetIds`, then waits for the task to stop and exits with the container's exit code.
  - **DeployServices** runs `deploy_services.sh`: `update-service --task-definition <latest revision>` for frontend, agent-api and health-analytics, then the executor last; `aws ecs wait services-stable` for each.
  - **Smoke** runs `smoke.sh`: a one-off task in the VPC that curls each `http://<name>:8000/healthz`, plus a load-balancer `/` that must return 302 to the Cognito domain. On failure it publishes to `dbops-ops-alerts` and exits 1.
  - The CodeBuild projects that run in the VPC use `appSubnetIds`. The Test project runs `uv run pytest -q` with a `postgres:16` sidecar and `DBOPS_TEST_PG_URL`.
  - IAM for CodeBuild is limited to the stacks, ECR repositories, ECS cluster and task definitions involved.

- [ ] **Step 1: Write the failing tests:**
  - `test_stage_order_exact`;
  - `test_mode_queued`;
  - `test_no_deploy_before_approve` (no action of category Deploy, and no CodeBuild that runs `cdk deploy`, `ecs` or `run-task`, appears before Approve);
  - `test_source_main_branch`;
  - `test_test_stage_has_postgres_and_cdk_tests`;
  - `test_still_latest_passes_on_same_sha`;
  - `test_still_latest_fails_when_head_moved` (Review Focus 4, with a fake `git` on PATH);
  - `test_run_migrate_propagates_exit_code` (a fake `aws` on PATH);
  - `test_deploy_services_executor_last`;
  - `test_smoke_alerts_on_failure`.
- [ ] **Step 2: Run the tests.** Run `uv run pytest infra/tests/test_pipeline.py infra/tests/test_pipeline_scripts.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite.** Expected: PASS. `cdk synth` lists the stacks `DbOpsEcr`, `DbOpsData`, `DbOpsAuth`, `DbOpsApp` and `DbOpsPipeline`.
- [ ] **Step 5: Commit.** `git commit -m "feat(infra): CodePipeline with approval, still-latest check, migrate, deploy and smoke"`.

---

### Task 16: README deployment section and first-deploy checklist

**Files:**
- Modify: `README.md` (a "Deploying to AWS" section: the stack list, context keys from `infra/cdk.context.example.json`, the 8 one-time operator steps from deployment design §8, the domain switch, cost, the first-deploy checklist from deployment design §9, and "rebuild from scratch")
- Modify: `.gitignore` (ignore `infra/cdk.out`, keep `infra/cdk.context.example.json`)
- Test: `tests/test_readme.py` (every context key in `DbOpsContext` is mentioned in the README; every script the README names exists)

- [ ] **Step 1: Write the failing test.**
- [ ] **Step 2: Run the test.** Run `uv run pytest tests/test_readme.py -q`. Expected: FAIL.
- [ ] **Step 3: Write the README section.**
- [ ] **Step 4: Run the full suite and ruff.** Expected: green.
- [ ] **Step 5: Commit.** `git commit -m "docs: deploying DB Ops to AWS"`.
