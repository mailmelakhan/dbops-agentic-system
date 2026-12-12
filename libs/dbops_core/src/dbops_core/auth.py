"""Cognito access-token verification and the revocation cache (spec §5.3, §5.7).

Never log a token: log only which check failed.
"""

import json
import logging
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import jwt
import sqlalchemy as sa

from dbops_core.errors import ApiProblem
from dbops_core.identity import Role

log = logging.getLogger(__name__)

LEEWAY_S = 30
JWKS_TIMEOUT_S = 5
# An unknown kid triggers at most one JWKS refetch per this many seconds, so random kids can't hammer Cognito.
UNKNOWN_KID_REFETCH_MIN_S = 60
ROLE_MESSAGE = "Your account has no role, or more than one. Ask a DB Ops admin."
UNAUTHENTICATED_MESSAGE = "Missing, invalid or expired sign-in token"

_REQUIRED_COGNITO_VARS = ("COGNITO_USER_POOL_ID", "COGNITO_APP_CLIENT_ID", "COGNITO_REGION")


class AuthUnavailable(Exception):
    """Identity can't be checked right now (JWKS unreachable, revocation list stale). Maps to 503 auth_unavailable."""


@dataclass(frozen=True)
class AuthConfig:
    mode: Literal["local", "cognito"]
    pool_id: str | None
    client_id: str | None
    region: str | None
    internal_token: str | None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "AuthConfig":
        mode = (env.get("AUTH_MODE") or "local").strip()
        if mode not in ("local", "cognito"):
            raise RuntimeError(f"AUTH_MODE must be 'local' or 'cognito', got {mode!r}")
        if mode == "cognito":
            for name in _REQUIRED_COGNITO_VARS:
                if not env.get(name):
                    raise RuntimeError(f"AUTH_MODE=cognito requires {name}")
        return cls(
            mode=mode,
            pool_id=env.get("COGNITO_USER_POOL_ID") or None,
            client_id=env.get("COGNITO_APP_CLIENT_ID") or None,
            region=env.get("COGNITO_REGION") or None,
            internal_token=env.get("DBOPS_INTERNAL_TOKEN") or None,
        )

    @property
    def issuer(self) -> str:
        return f"https://cognito-idp.{self.region}.amazonaws.com/{self.pool_id}"

    @property
    def jwks_url(self) -> str:
        return f"{self.issuer}/.well-known/jwks.json"


@dataclass(frozen=True)
class VerifiedToken:
    username: str
    role: Role
    issued_at: datetime


def _http_fetch(url: str) -> Callable[[], dict]:
    def fetch() -> dict:
        with urllib.request.urlopen(url, timeout=JWKS_TIMEOUT_S) as resp:
            return json.load(resp)
    return fetch


class _Reject(Exception):
    """Internal: a verification check failed. The reason is logged, never returned."""


class TokenVerifier:
    def __init__(self, cfg: AuthConfig, fetch_jwks: Callable[[], dict] | None = None,
                 clock: Callable[[], float] = time.time):
        if cfg.mode != "cognito":
            raise ValueError("TokenVerifier needs AUTH_MODE=cognito")
        self._cfg = cfg
        self._issuer = cfg.issuer
        self._fetch = fetch_jwks or _http_fetch(cfg.jwks_url)
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: dict[str, jwt.PyJWK] | None = None
        self._last_unknown_kid_refetch: float | None = None

    # --- JWKS ---------------------------------------------------------------------------------

    def _load_keys(self) -> dict[str, jwt.PyJWK]:
        try:
            jwks = jwt.PyJWKSet.from_dict(self._fetch())
        except Exception as exc:  # network, JSON, or no usable keys
            log.warning("auth: JWKS fetch failed: %s", type(exc).__name__)
            raise AuthUnavailable("JWKS unavailable") from exc
        return {k.key_id: k for k in jwks.keys if k.key_id}

    def _key_for(self, kid: str) -> jwt.PyJWK:
        with self._lock:
            if self._keys is None:
                self._keys = self._load_keys()
            if kid in self._keys:
                return self._keys[kid]
            now = self._clock()
            last = self._last_unknown_kid_refetch
            if last is not None and now - last < UNKNOWN_KID_REFETCH_MIN_S:
                raise _Reject("unknown kid (refetch throttled)")
            self._last_unknown_kid_refetch = now
            self._keys = self._load_keys()
            if kid in self._keys:
                return self._keys[kid]
            raise _Reject("unknown kid")

    # --- verification -------------------------------------------------------------------------

    def verify(self, token: str) -> VerifiedToken:
        try:
            claims = self._verified_claims(token)
        except _Reject as exc:
            log.info("auth: token rejected: %s", exc)
            raise ApiProblem(401, "unauthenticated", UNAUTHENTICATED_MESSAGE) from None

        username = claims["username"]
        groups = claims.get("cognito:groups") or []
        if not isinstance(groups, list):
            groups = []
        roles = {Role(g) for g in groups if g in Role._value2member_map_}
        if len(roles) != 1:
            log.info("auth: user %r has %d DB Ops role groups", username, len(roles))
            raise ApiProblem(403, "forbidden", ROLE_MESSAGE)
        return VerifiedToken(username, roles.pop(), datetime.fromtimestamp(claims["iat"], UTC))

    def _verified_claims(self, token: str) -> dict:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise _Reject(f"malformed token ({type(exc).__name__})") from None
        if header.get("alg") != "RS256":
            raise _Reject(f"alg {header.get('alg')!r} not allowed")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise _Reject("no kid")
        key = self._key_for(kid)  # may raise AuthUnavailable
        try:
            claims = jwt.decode(
                token, key, algorithms=["RS256"], issuer=self._issuer, leeway=LEEWAY_S,
                options={"require": ["exp", "iat", "iss"], "verify_exp": False, "verify_aud": False},
            )
        except jwt.PyJWTError as exc:
            raise _Reject(f"{type(exc).__name__}: {exc}") from None
        # Expiry is checked here, against the injected clock, with the same leeway PyJWT would use.
        exp, iat = claims["exp"], claims["iat"]
        if not isinstance(exp, int | float) or not isinstance(iat, int | float):
            raise _Reject("exp/iat not numeric")
        if exp <= self._clock() - LEEWAY_S:
            raise _Reject("expired")
        # Cognito access tokens have no aud: check token_use and client_id by hand.
        if claims.get("token_use") != "access":
            raise _Reject(f"token_use {claims.get('token_use')!r}")
        if claims.get("client_id") != self._cfg.client_id:
            raise _Reject("client_id mismatch")
        username = claims.get("username")
        if not isinstance(username, str) or not username:
            raise _Reject("no username claim")
        return claims


class RevocationCache:
    """In-memory copy of auth_revocations, refreshed every `refresh_s`; fails closed after `stale_after_s`."""

    def __init__(self, engine: sa.Engine, refresh_s: float = 10, stale_after_s: float = 60,
                 clock: Callable[[], float] = time.monotonic, *,
                 load: Callable[[sa.Connection], dict[str, datetime]]):
        self._engine = engine
        self._refresh_s = refresh_s
        self._stale_after_s = stale_after_s
        self._clock = clock
        self._load = load
        self._lock = threading.Lock()
        self._revoked: dict[str, datetime] = {}
        self._last_success: float | None = None
        self._last_attempt: float | None = None

    def _refresh_if_due(self) -> None:
        now = self._clock()
        with self._lock:
            if self._last_attempt is not None and now - self._last_attempt < self._refresh_s:
                return
            self._last_attempt = now
            try:
                with self._engine.connect() as conn:
                    rows = self._load(conn)
            except Exception as exc:  # noqa: BLE001 - any failure keeps the last copy; staleness fails closed
                log.warning("auth: revocation list refresh failed: %s: %s", type(exc).__name__, exc)
                return
            self._revoked = {u: _as_utc(t) for u, t in rows.items()}
            self._last_success = now

    def is_revoked(self, username: str, issued_at: datetime) -> bool:
        self._refresh_if_due()
        now = self._clock()
        if self._last_success is None or now - self._last_success > self._stale_after_s:
            raise AuthUnavailable("revocation list is stale")
        revoked_at = self._revoked.get(username)
        return revoked_at is not None and _as_utc(issued_at) <= revoked_at


def _as_utc(t: datetime) -> datetime:
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)
