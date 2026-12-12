"""Who is using this tab (spec §5.2).

local mode: the user who logged in through the form (users.yaml), unchanged.
cognito mode: the load balancer signs the user in and puts their Cognito access token in the `x-amzn-oidc-accesstoken`
header of the tab's opening request. It is read and verified once per session; every backend call then forwards it
as a bearer token. Streamlit never sees a refreshed token, so when a service answers 401 the session has ended.

Never log or show the token.
"""

import functools
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

import streamlit as st
from dbops_core.auth import AuthConfig, AuthUnavailable, TokenVerifier
from dbops_core.errors import ApiProblem

from dbops_frontend.api.base import SessionEnded
from dbops_frontend.auth import Role, User
from dbops_frontend.config import load_settings

log = logging.getLogger(__name__)

TOKEN_HEADER = "x-amzn-oidc-accesstoken"
IDENTITY_KEY = "identity"
ENDED_KEY = "session_ended"

@dataclass(frozen=True)
class SessionIdentity:
    username: str
    display_name: str
    role: Role
    token: str | None  # the Cognito access token; None in local mode

    def __repr__(self) -> str:  # keep the token out of reprs, logs and tracebacks
        return f"SessionIdentity(username={self.username!r}, role={self.role!r})"


# One verifier per process (its JWKS cache is shared by every session), keyed by pool, client and region.
_VERIFIERS: dict[tuple[str | None, str | None, str | None], TokenVerifier] = {}
_VERIFIERS_LOCK = threading.Lock()


def verifier_key(cfg: AuthConfig) -> tuple[str | None, str | None, str | None]:
    return (cfg.pool_id, cfg.client_id, cfg.region)


def get_verifier(cfg: AuthConfig) -> TokenVerifier:
    key = verifier_key(cfg)
    with _VERIFIERS_LOCK:
        verifier = _VERIFIERS.get(key)
        if verifier is None:
            verifier = _VERIFIERS[key] = TokenVerifier(cfg)
        return verifier


def is_cognito() -> bool:
    return load_settings().auth_mode == "cognito"


def current_identity() -> SessionIdentity | None:
    """The identity of this session.

    local: the logged-in `User` with token=None, or None before login.
    cognito: verifies the header token on the session's first run and keeps the result in session_state. Raises
    `SessionEnded` (no header, or token rejected), `ApiProblem` 403 (no role, or more than one), or `AuthUnavailable`.
    """
    settings = load_settings()
    if settings.auth_mode != "cognito":
        user = st.session_state.get("user")
        return None if user is None else SessionIdentity(user.username, user.display_name, user.role, None)

    if st.session_state.get(ENDED_KEY):
        raise SessionEnded("session")
    identity = st.session_state.get(IDENTITY_KEY)
    if identity is not None:
        return identity
    token = st.context.headers.get(TOKEN_HEADER)
    if not token:
        log.info("auth: no %s header on the opening request", TOKEN_HEADER)
        raise SessionEnded("session")
    try:
        verified = get_verifier(settings.auth).verify(token)
    except ApiProblem as exc:
        if exc.status == 401:
            raise SessionEnded("session") from None
        raise
    role = Role(verified.role.value)
    identity = SessionIdentity(verified.username, verified.username, role, token)
    st.session_state[IDENTITY_KEY] = identity
    # The views read the user from here, in both modes.
    st.session_state["user"] = User(identity.username, identity.display_name, role)
    return identity


def bearer_token() -> str | None:
    """The token to forward on backend calls: set in cognito mode, None in local mode."""
    identity = st.session_state.get(IDENTITY_KEY)
    return identity.token if identity is not None else None


def end_session() -> None:
    """Mark this session ended and rerun the whole app, which then shows only the session-ended screen."""
    st.session_state[ENDED_KEY] = True
    st.session_state.pop(IDENTITY_KEY, None)
    st.rerun(scope="app")


def ends_session_on_401[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """For code that can run on its own (fragments): a SessionEnded raised inside ends the session cleanly."""

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return fn(*args, **kwargs)
        except SessionEnded:
            end_session()
            raise  # unreachable: st.rerun raises

    return wrapper


# --- screens -------------------------------------------------------------------------------------------------------

def session_ended_screen() -> None:
    st.title("DB Ops")
    st.warning("Your session has ended")
    # /logout, not /: after a revocation the load balancer's session cookie still holds the rejected token (for up to
    # 12 h), so reloading / would loop back here. /logout clears that cookie and the Cognito session, then returns to
    # sign-in. target=_self: this tab, not Streamlit's default new tab.
    st.markdown('<a href="/logout" target="_self">Sign in again</a>', unsafe_allow_html=True)


def forbidden_screen(message: str) -> None:
    st.title("DB Ops")
    st.error(message)
    st.markdown('<a href="/logout" target="_self">Log out</a>', unsafe_allow_html=True)


def unavailable_screen() -> None:
    st.title("DB Ops")
    st.warning("Sign-in can't be checked right now. Try again in a moment.")
    if st.button("Retry", key="auth_retry"):
        st.rerun()


def require_identity() -> SessionIdentity | None:
    """The app's gate. cognito mode: returns the identity, or draws why there is none and stops the script.
    local mode: returns the logged-in user, or None (the caller shows the login form)."""
    try:
        return current_identity()
    except SessionEnded:
        session_ended_screen()
    except ApiProblem as exc:
        forbidden_screen(exc.message)
    except AuthUnavailable:
        unavailable_screen()
    st.stop()
