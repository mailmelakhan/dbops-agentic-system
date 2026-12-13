# DB Ops: real login with Amazon Cognito: design

Status: approved 2026-12-12

Builds on:
- [Part 1](2026-11-14-db-ops-frontend-design.md): identity, roles and the interim header identity (§5).
- [Part 3](2026-12-03-executor-design.md): §4 chose to keep header identity and postpone real login (option A). This is that later part.

Where this document says nothing, those specs still hold. A separate design covers deploying DB Ops to AWS and the CodePipeline. That design provisions the load balancer, the Cognito user pool and the IAM roles this one relies on.

## 1. Intent

DB Ops is going to run in AWS for a DBA team. The deployed version must not depend on `users.yaml`: hardcoded users and password hashes in a file, plus services that trust a username header behind one shared secret. Instead, the team manages its own users and roles (user). Nobody's identity lives in an outside company directory (user), so DB Ops gets its own user store.

## 2. Decisions taken in conversation

| Topic | Decision | By |
|---|---|---|
| Where users live | Managed by the team itself; no corporate identity provider | user |
| Approach | **A.** Amazon Cognito user pool; the load balancer signs people in; every service verifies the Cognito token | user |
| Who manages users | An admin page inside DB Ops, for PRIVILEGED users only | user |
| MFA | Required for everyone | user |
| Order | Login is designed first; the deployment and pipeline design follows and builds the pieces login relies on | my proposal, not objected to |
| Keeping sessions working | **Option 1.** The access token lives as long as the session (12 h). A revocation list in Postgres cuts access on the next request after an admin disables or re-roles someone (§5.7). Rejected: auto-reloading every 15 min (loses form state) and a background token fetch from the browser (new moving part, token readable in the browser) | user |

## 3. Goals, non-goals, anti-goals

**Goals**
- In AWS, nobody reaches the Streamlit app without signing in through Cognito with a password and a TOTP code.
- The three roles (READ, SAFE-WRITE, PRIVILEGED) come from Cognito groups. Every service decides the caller's role from a token it verified itself, never from a header it can't check.
- PRIVILEGED users add, disable, re-enable and reset users, and change roles, on an admin page. Every change is in the audit log.
- A user disabled or re-roled on the admin page loses their old access on their very next request (§5.7).
- Local compose and the test suite keep working without AWS.

**Non-goals**
- A corporate identity provider or SSO federation. It can be added to the same user pool later.
- Self sign-up. Only admins create users.
- SMS MFA. TOTP authenticator apps only.
- Per-database or per-env permissions. The three roles stay global.
- Deploying anything. The deployment design does that.

**Anti-goals: these count as failures even if everything else works**
- Any request from a browser reaching a backend service with an identity the service did not verify itself.
- A user who keeps access after an admin disabled them, beyond the token lifetime.
- The whole team locked out: no PRIVILEGED user left, or the only admin demoting themselves.
- agent-api, the service that runs the LLM, holding any permission to change users.
- Passwords, temporary passwords or MFA secrets passing through DB Ops code or logs.

## 4. Approaches

| | Approach | Outcome |
|---|---|---|
| **A** | **Cognito user pool. The load balancer authenticates (ALB `authenticate-cognito`) before Streamlit; services verify the Cognito access token** | **Chosen**: Cognito provides reset, invites, lockout and MFA; unauthenticated traffic never reaches Streamlit |
| B | Cognito, with sign-in inside Streamlit (`st.login`, OIDC) | Rejected: Streamlit is reachable before sign-in, and passing the token to the services depends on what this Streamlit version exposes |
| C | Users, hashes and token signing in DB Ops' own Postgres | Rejected: DB Ops would own password reset, lockout, MFA and key management |

## 5. How it works

```
browser ──HTTPS──▶ ALB ── authenticate-cognito (managed login: password + TOTP) ──▶ Cognito user pool
                    │  adds x-amzn-oidc-accesstoken (the user's Cognito access token)
                    ▼
                 frontend (Streamlit) ── Authorization: Bearer <access token> ──▶ agent-api / executor / health-analytics
                                                                                   │ each verifies the token itself
            agent-api run worker ── service token + X-DBOps-User (internal only) ──▶ health-analytics
            executor /admin/users ── cognito-idp Admin* (one user pool only) ──▶ Cognito
```

### 5.1 Two modes

`AUTH_MODE` (all four services):
- **`local`** (default). Today's behaviour: `users.yaml`, the login form, and service token plus `X-DBOps-User` on every call. Used by compose and the tests.
- **`cognito`**. Used in AWS. It needs `COGNITO_USER_POOL_ID`, `COGNITO_APP_CLIENT_ID` and `COGNITO_REGION`. `DBOPS_USERS_FILE` is not read.

A service started in `cognito` mode without those values refuses to start with a clear error (my call).

### 5.2 Sign-in (cognito mode)

- **Cognito user pool:**
  - Each user's username is a short name like `lakhan`. The email is a required attribute used for invites and resets.
  - MFA is **required**, TOTP only.
  - Self sign-up is off.
  - Advanced security / threat protection (compromised-credential and adaptive checks) is off unless the deployment design turns it on.
- **App client:**
  - authorization-code flow, with a client secret (the load balancer needs one);
  - scopes `openid email profile`;
  - **access token 12 hours**, ID token 12 hours, refresh token 12 hours (user decision via option 1; the values are my call).
- **Load balancer:** the HTTPS listener's default action is `authenticate-cognito` and then forwards to the frontend.
  - **Session:** the session cookie lives 12 hours.
  - **What a user sees:** someone signed in has to repeat sign-in and MFA at most every 12 hours.
  - **Why the token lives the whole session:** Streamlit receives request headers once, when the tab opens; later reruns travel over one WebSocket, so it never sees a refreshed token. The access token therefore has to last the whole session, and §5.7 provides revocation.
- **First sign-in:** Cognito managed login asks for a new password and for TOTP enrolment.
- **The frontend:**
  - It reads `x-amzn-oidc-accesstoken` from `st.context.headers` (the headers of the tab's opening request) and verifies it like the services do (§5.3).
  - When the token has expired or a service answers 401, the page says "Your session has ended" with a **Sign in again** link that reloads the page. The load balancer then signs the user in afresh.
  - The login form is not shown in cognito mode.
  - "Log out" goes to `/logout`. A listener rule sends that path to a tiny handler that expires the load balancer's session cookies and redirects to Cognito's `/logout` endpoint. The builder picks the handler (for example a Lambda target or a fixed-response plus redirect rule), but the requirement holds: logging out must end both the load-balancer session and the Cognito session.

### 5.3 Verifying the token (every service, cognito mode)

A new `dbops_core.auth` module, used by `CallerDep`:
- Read `Authorization: Bearer <token>`.
- Verify:
  - the RS256 signature against the pool's JWKS (`https://cognito-idp.<region>.amazonaws.com/<pool>/.well-known/jwks.json`), cached and re-fetched when an unknown `kid` appears;
  - `iss` equals the pool's issuer URL;
  - `token_use` is `access`;
  - `client_id` equals the app client;
  - `exp` is in the future, with 30 seconds of leeway.
- `Caller.username` is the token's `username` claim. `Caller.role` comes from `cognito:groups`:
  - It must contain exactly one of `READ`, `SAFE-WRITE`, `PRIVILEGED`.
  - Zero or several gives `403 forbidden`, "Your account has no role, or more than one. Ask a DB Ops admin." (my call).
- Then check the revocation list (§5.7). A token issued (`iat`) at or before the user's latest revocation is refused with `401 unauthenticated`.
- Any verification failure gives `401 unauthenticated`. The response never says which check failed, but the log does.
- An `X-DBOps-User` header is ignored when a bearer token is present.

### 5.4 Calls between services

The agent-api run worker calls health-analytics (`get_database_health`) on behalf of a user, sometimes long after the user's request, and a 15-minute token may have expired by then.
- **Decision (my call):** in cognito mode, exactly **one** internal path keeps a shared secret: agent-api → health-analytics (read-only health data).
  - It uses a dedicated secret, `DBOPS_INTERNAL_TOKEN`, from Secrets Manager. Only agent-api and health-analytics receive it.
  - agent-api sends it with `X-DBOps-User` and `X-DBOps-Role`. These carry the user and role agent-api verified from the Cognito token when the run was created.
- **health-analytics** accepts either a verified bearer token or `DBOPS_INTERNAL_TOKEN` with those two headers. It trusts the role header only alongside a valid internal token. All its endpoints are read-only except `/refresh` and `POST /reports/*`, which are harmless.
- **The executor and agent-api accept bearer tokens only.** In cognito mode they reject the service-token scheme entirely.
  - This means agent-api (the LLM service) can never call the executor's approval or `/admin/users*` endpoints as anyone.
  - The frontend never holds any internal secret, so a browser-originated request can only carry a Cognito token.
- `DBOPS_SERVICE_TOKEN` is not set in cognito mode. The deployment design must keep the backend services unreachable from outside the VPC.

### 5.5 The admin page (PRIVILEGED only)

**New page.** "Users" (👥) appears in the navigation only for PRIVILEGED users, after Audit & reports.

**What it shows.** A table of users: username, email, role, status (enabled, disabled, or must change password), MFA set up (yes or no), and created date.

**What an admin can do:**

| Action | Effect in Cognito | Audit action |
|---|---|---|
| **Add user** (username, email, role) | `AdminCreateUser` (Cognito emails a temporary password) + `AdminAddUserToGroup` | `user.created` |
| **Change role** | Remove from the old group, add to the new one, `AdminUserGlobalSignOut`, and a revocation row (§5.7), so the user signs in again and gets a token with the new role | `user.role_changed` (old → new) |
| **Disable** | `AdminDisableUser` + `AdminUserGlobalSignOut` + a revocation row (§5.7) | `user.disabled` |
| **Enable** | `AdminEnableUser` | `user.enabled` |
| **Reset password** | `AdminResetUserPassword` (Cognito emails a code) | `user.password_reset` |
| **Reset MFA** (lost phone) | `AdminDeleteSoftwareToken`. MFA is required and no other factor exists, so Cognito asks for TOTP enrolment (`MFA_SETUP`) at the next sign-in. `AdminSetUserMFAPreference` only changes a preference and leaves the authenticator registered | `user.mfa_reset` |
| **Resend invite** | `AdminCreateUser` with `MessageAction=RESEND` | `user.invite_resent` |

**Guards** (server-side, my call):
- An admin can't change their own role or disable themselves. This gives `409 self_change`.
- The last enabled PRIVILEGED user can't be demoted or disabled. This gives `409 last_admin`.
- A username must be 3–32 characters of lowercase letters, digits, `.`, `_` or `-`. A username or email that already exists gives `409 exists`.

Confirmation dialogs repeat the user and the action, as Approvals does.

**Where the endpoints live.** New `/admin/users*` endpoints in the **executor** (`contracts/executor.yaml`), requiring PRIVILEGED. The executor is already the only service that writes to AWS. Its task role gains exactly the Cognito actions the page needs, on the one user pool's ARN:
- the actions in the table above;
- `AdminRemoveUserFromGroup`;
- `ListUsers`, `ListUsersInGroup` (for the last-admin check), `AdminGetUser` (for the "MFA set up" column) and `AdminListGroupsForUser`. agent-api and health-analytics get no Cognito permission. A test pins this, as the existing IAM policy tests do.

**Local mode.** The page lists `users.yaml` read-only and explains that user management runs in AWS.

### 5.6 First admin

A script, `scripts/bootstrap-admin.sh <username> <email>`, uses the AWS CLI with an operator's own credentials. It creates the user and adds them to `PRIVILEGED`. It runs once after the deployment creates the pool, and is documented in the README.

### 5.7 Revocation list

**Why:** access tokens last the session (§5.2), so disabling someone in Cognito alone wouldn't stop a token they already hold.

**The table.** `auth_revocations(username PK, revoked_at timestamptz, reason)` lives in the shared Postgres (a new migration).
- **Written by** the executor's admin endpoints, in the same request as the Cognito call. Disable and role change set `revoked_at = now()`, overwriting any older value. The executor writes the row **before** the Cognito call, so a failure between the two still revokes.
- **Read by** every service during token verification (§5.3). A token whose `iat` is at or before `revoked_at` is refused.
- **Cache:** each service keeps the table in memory and refreshes it every **10 seconds** (my call), so a revocation takes effect within about 10 seconds. Revocations take effect within the cache period on every replica. If a refresh fails, the service keeps the last copy and logs it; after 60 seconds without a successful refresh, it refuses all bearer tokens and returns 503. It fails closed (my call).
- **Re-enabling** a user does not delete the row. Their next sign-in issues a token with a later `iat`, which passes.

**Known limit:** a user disabled or re-grouped directly in the AWS console, bypassing the admin page, keeps their current session until it expires (at most 12 h). The README says to use the admin page, or to also add a revocation row with `scripts/revoke-user.sh <username>` (a one-line insert, added with the bootstrap script).

### 5.8 Audit and history

- Audit rows keep recording `Caller.username`. Usernames stay short names, so new rows match existing history.
- The admin actions above add audit rows with `tool` = `users` and `database` empty. The detail holds the target username, and old and new role where relevant, but **never** a password or code.
- Audit & reports' user filter works unchanged.

## 6. API (contract changes)

- **All three service contracts:** a new security scheme `bearer` (HTTP bearer, JWT). A new `403 forbidden` response is added where roles are checked.
  - **agent-api and the executor:** each operation accepts `bearer`, or the existing `dbopsUser`+`serviceToken` in local mode only.
  - **health-analytics:** each operation additionally accepts the internal scheme (`internalToken` + `dbopsUser` + `dbopsRole`) in cognito mode (§5.4).
- **`contracts/executor.yaml`:** new endpoints:
  - `GET /admin/users`
  - `POST /admin/users`
  - `POST /admin/users/{username}/role`
  - `POST /admin/users/{username}/disable`
  - `POST /admin/users/{username}/enable`
  - `POST /admin/users/{username}/reset-password`
  - `POST /admin/users/{username}/reset-mfa`
  - `POST /admin/users/{username}/resend-invite`

  New `AdminUser` schema `{username, email, role, status, mfa_enabled, created_at}` and new errors `409 self_change | last_admin | exists`.
- **Mock backend:** implements the admin endpoints against an in-memory user list, so the frontend tests keep running.

## 7. Configuration

| Variable | Services | Purpose |
|---|---|---|
| `AUTH_MODE` | all | `local` (default) or `cognito` |
| `COGNITO_USER_POOL_ID`, `COGNITO_APP_CLIENT_ID`, `COGNITO_REGION` | all, in cognito mode | token verification; the executor also uses the pool ID for admin calls |
| `DBOPS_SERVICE_TOKEN` | all | local mode only |
| `DBOPS_INTERNAL_TOKEN` | agent-api, health-analytics | cognito mode: the one internal call path (§5.4) |

The deployment design supplies these values and the IAM grants.

## 8. Testing

- **Token verification:** tokens signed by a test RSA key, with a fake JWKS endpoint. Cases:
  - a valid token;
  - expired;
  - wrong `iss`, wrong `client_id`, or `token_use=id`;
  - an unknown `kid` (forces one JWKS re-fetch, then 401);
  - no group, or two groups (403);
  - revoked: a token with `iat` at or before `revoked_at` gives 401, and a token issued later passes;
  - the revocation cache: a new row takes effect after the refresh period, and the service fails closed (503) when the refresh has failed for 60 s;
  - `X-DBOps-User` ignored when a bearer token is present.
- **Admin endpoints** run against a fake Cognito client (in the style of `dbops_core_testing`). Cases:
  - every action and its audit row;
  - `self_change`, `last_admin` and `exists`;
  - IAM: only the executor's policy has `cognito-idp:` actions, and only on the pool ARN.
- **Frontend:**
  - in cognito mode with a fake header, there is no login form, the token is forwarded as a bearer token, and logout links to `/logout`;
  - the Users page appears for PRIVILEGED users only, with all actions against the mock.
- The **local mode** suite is unchanged and stays green.
- Admin disable and role change write the revocation row before calling Cognito, and the row survives a Cognito failure.
- **Frontend:** an expired token, or a 401 from a service, shows "Your session has ended" with a reload link.
- **Not testable in CI:** the load balancer and Cognito wiring. The deployment design's smoke test covers them: sign-in with MFA, a role change taking effect, and a disabled user losing access on their next action.

## 9. Left to the builder

- **Libraries:** the JWT library (for example `PyJWT[crypto]`) and the JWKS cache details.
- **Logout handler:** how `/logout` is implemented, within §5.2's requirement.
- **Admin page layout:** within part 1's visual rules.
- **Errors:** wording of Cognito error messages shown to admins.

## 10. Out of scope

- SSO federation (Entra ID, Okta, Google). The pool can add it later.
- Per-database permissions.
- Infrastructure, deployment and pipeline (the next design).
