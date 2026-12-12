"""Who is calling: AUTH_MODE=local (service token + X-DBOps-User, roles from users.yaml) or AUTH_MODE=cognito
(a verified Cognito access token; on health-analytics also the internal token + X-DBOps-User + X-DBOps-Role).
Spec §5.1, §5.3, §5.4."""

from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

import sqlalchemy as sa
import yaml
from fastapi import Depends, FastAPI, Request

from dbops_core.errors import ApiProblem

if TYPE_CHECKING:  # dbops_core.auth imports Role from here, so it is imported lazily at run time
    from dbops_core.auth import AuthConfig, RevocationCache, TokenVerifier

log = logging.getLogger(__name__)

AUTH_UNAVAILABLE_MESSAGE = "Sign-in can't be checked right now"


class Role(StrEnum):
    READ = "READ"
    SAFE_WRITE = "SAFE-WRITE"
    PRIVILEGED = "PRIVILEGED"

    @property
    def rank(self) -> int:
        return {"READ": 0, "SAFE-WRITE": 1, "PRIVILEGED": 2}[self.value]


@dataclass(frozen=True)
class Caller:
    username: str
    role: Role


def load_roles(path: Path) -> dict[str, Role]:
    users = yaml.safe_load(Path(path).read_text())["users"]
    return {u["username"]: Role(u["role"]) for u in users}


@dataclass
class AuthState:
    """What get_caller needs, kept on `app.state.auth`. Local mode fills roles and service_token; cognito mode fills
    verifier and revocations, plus internal_token when the internal path is accepted (health-analytics only)."""

    mode: Literal["local", "cognito"]
    roles: dict[str, Role] | None = None
    service_token: str | None = None
    verifier: TokenVerifier | None = None
    revocations: RevocationCache | None = None
    internal_token: str | None = None


def install_auth(app: FastAPI, cfg: AuthConfig, *, engine: sa.Engine, users_file: Path | None,
                 service_token: str | None, accept_internal: bool) -> None:
    """Set `app.state.auth`. Cognito mode never reads `users_file`; `accept_internal` is True for health-analytics only,
    and then only when DBOPS_INTERNAL_TOKEN is set."""
    if cfg.mode == "local":
        if users_file is None:
            raise RuntimeError("AUTH_MODE=local requires DBOPS_USERS_FILE")
        app.state.auth = AuthState("local", roles=load_roles(users_file), service_token=service_token or "")
        return
    from dbops_core import revocations
    from dbops_core.auth import RevocationCache, TokenVerifier

    app.state.auth = AuthState("cognito", verifier=TokenVerifier(cfg),
                               revocations=RevocationCache(engine, load=revocations.load_all),
                               internal_token=(cfg.internal_token or None) if accept_internal else None)


def get_caller(request: Request) -> Caller:
    """Identify the caller according to `app.state.auth.mode`."""
    auth: AuthState = request.app.state.auth
    if auth.mode == "local":
        return _local_caller(request, auth)
    from dbops_core.auth import AuthUnavailable

    try:
        return _cognito_caller(request, auth)
    except AuthUnavailable as exc:
        log.warning("auth: unavailable: %s", exc)
        raise ApiProblem(503, "auth_unavailable", AUTH_UNAVAILABLE_MESSAGE) from None


def _local_caller(request: Request, auth: AuthState) -> Caller:
    """The two identity headers. The role always comes from users.yaml."""
    token = request.headers.get("X-DBOps-Service-Token", "")
    username = request.headers.get("X-DBOps-User", "")
    expected = auth.service_token
    if not hmac.compare_digest(token.encode(), expected.encode()):
        raise ApiProblem(401, "unauthenticated", "Missing or wrong service token")
    role = auth.roles.get(username)
    if role is None:
        raise ApiProblem(401, "unauthenticated", f"Unknown user {username!r}")
    return Caller(username, role)


def _cognito_caller(request: Request, auth: AuthState) -> Caller:
    """A bearer token wins whenever an Authorization header is present (X-DBOps-User/Role are then ignored).
    Without one, only the internal path can succeed, and only where it is accepted. The service token never works."""
    from dbops_core.auth import UNAUTHENTICATED_MESSAGE

    header = request.headers.get("Authorization")
    if header is not None:
        scheme, _, token = header.strip().partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            log.info("auth: Authorization header is not a bearer token")
            raise ApiProblem(401, "unauthenticated", UNAUTHENTICATED_MESSAGE)
        verified = auth.verifier.verify(token)
        if auth.revocations.is_revoked(verified.username, verified.issued_at):
            log.info("auth: token for %r issued before its revocation", verified.username)
            raise ApiProblem(401, "unauthenticated", UNAUTHENTICATED_MESSAGE)
        return Caller(verified.username, verified.role)

    presented = request.headers.get("X-DBOps-Internal-Token")
    if auth.internal_token and presented is not None:
        if not hmac.compare_digest(presented.encode(), auth.internal_token.encode()):
            log.info("auth: wrong internal token")
            raise ApiProblem(401, "unauthenticated", UNAUTHENTICATED_MESSAGE)
        username = request.headers.get("X-DBOps-User", "")
        try:
            role = Role(request.headers.get("X-DBOps-Role", ""))
        except ValueError:
            role = None
        if not username or role is None:
            log.info("auth: internal call without a user or a valid role")
            raise ApiProblem(401, "unauthenticated", UNAUTHENTICATED_MESSAGE)
        return Caller(username, role)

    log.info("auth: no bearer token")
    raise ApiProblem(401, "unauthenticated", UNAUTHENTICATED_MESSAGE)


CallerDep = Annotated[Caller, Depends(get_caller)]
