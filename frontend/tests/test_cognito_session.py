"""Cognito mode (spec §5.2): the load balancer's access token, bearer calls to every service, session-ended screen."""

import socket
import threading
import time
from pathlib import Path

import httpx
import jwt
import pytest
import uvicorn
from dbops_core_testing.fake_jwt import FakeIssuer
from fastapi.responses import JSONResponse
from mock_backend.app import create_app
from streamlit.runtime.context import ContextProxy
from streamlit.testing.v1 import AppTest

APP = str(Path(__file__).resolve().parents[1] / "app.py")
HEADER = "x-amzn-oidc-accesstoken"
TOKEN = "recorder-service-token"  # only between the recorder and the mock behind it
UNAUTHENTICATED = {"error": {"code": "unauthenticated", "message": "Missing, invalid or expired sign-in token"}}


@pytest.fixture(scope="module")
def issuer():
    return FakeIssuer()


class Recorder:
    """A stand-in for every backend: records each request's headers, then answers from the mock backend (as the
    bearer's user), or 401 when told to."""

    def __init__(self, users_file):
        self.requests: list[dict[str, str]] = []
        self.status = 200
        self.reject_method: str | None = None  # with status 401: reject only this method (None: every request)
        mock = create_app(users_file, TOKEN, time_scale=0.0)

        async def app(scope, receive, send):
            if scope["type"] != "http":
                return await mock(scope, receive, send)
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            self.requests.append(headers)
            if self.status == 401 and self.reject_method in (None, scope["method"]):
                return await JSONResponse(UNAUTHENTICATED, status_code=401)(scope, receive, send)
            user = jwt.decode(headers.get("authorization", "Bearer x").split()[-1],
                              options={"verify_signature": False}).get("username", "")
            rest = [(k, v) for k, v in scope["headers"] if k.lower() != b"authorization"]
            scope = {**scope, "headers": [*rest, (b"x-dbops-user", user.encode()),
                                          (b"x-dbops-service-token", TOKEN.encode())]}
            return await mock(scope, receive, send)

        self.app = app


@pytest.fixture
def recorder(users_file):
    rec = Recorder(users_file)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(rec.app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("recorder did not start")
        time.sleep(0.02)
    rec.url = f"http://127.0.0.1:{port}"
    yield rec
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def cognito(monkeypatch, issuer, recorder):
    """AUTH_MODE=cognito against the recorder, no service token, a verifier that trusts `issuer`.

    Returns a factory: cognito(token) -> AppTest over app.py whose opening request carried `token` (None: no header).
    """
    from dbops_core.auth import AuthConfig, TokenVerifier
    from dbops_frontend import session

    monkeypatch.setenv("AUTH_MODE", "cognito")
    monkeypatch.setenv("COGNITO_USER_POOL_ID", issuer.pool_id)
    monkeypatch.setenv("COGNITO_APP_CLIENT_ID", issuer.client_id)
    monkeypatch.setenv("COGNITO_REGION", issuer.region)
    monkeypatch.delenv("DBOPS_SERVICE_TOKEN", raising=False)
    for var in ("AGENT_API_URL", "EXECUTOR_URL", "HEALTH_URL"):
        monkeypatch.setenv(var, recorder.url)
    cfg = AuthConfig.from_env({"AUTH_MODE": "cognito", "COGNITO_USER_POOL_ID": issuer.pool_id,
                               "COGNITO_APP_CLIENT_ID": issuer.client_id, "COGNITO_REGION": issuer.region})
    monkeypatch.setattr(session, "_VERIFIERS", {session.verifier_key(cfg): TokenVerifier(cfg, fetch_jwks=issuer.jwks)})

    def make(token: str | None) -> AppTest:
        headers = {} if token is None else {HEADER: token}
        monkeypatch.setattr(ContextProxy, "headers", property(lambda self: headers))
        return AppTest.from_file(APP, default_timeout=15)

    return make


def _texts(at) -> str:
    return " ".join(e.value for e in [*at.markdown, *at.title, *at.header, *at.error, *at.warning, *at.info]
                    if isinstance(e.value, str))


def _session_ended(at) -> bool:
    links = [m.value for m in at.markdown if "Sign in again" in m.value]
    return ("Your session has ended" in _texts(at) and len(links) == 1
            and 'href="/logout"' in links[0] and 'target="_self"' in links[0])


def test_no_login_form_in_cognito_mode(cognito, issuer):
    at = cognito(issuer.token("lakhan", ["PRIVILEGED"]))
    at.run()
    assert not at.exception
    assert not at.text_input  # no Username / Password
    identity = at.session_state["identity"]
    assert (identity.username, identity.display_name, identity.role) == ("lakhan", "lakhan", "PRIVILEGED")
    assert at.session_state["user"].username == "lakhan"
    assert at.header[0].value == "Chat"


def test_bearer_forwarded_no_service_token(cognito, issuer, recorder):
    token = issuer.token("geeta", ["SAFE-WRITE"])
    at = cognito(token)
    at.run()
    assert recorder.requests, "the page made no backend call"
    for headers in recorder.requests:
        assert headers["authorization"] == f"Bearer {token}"
        assert "x-dbops-service-token" not in headers
        assert "x-dbops-user" not in headers
        assert "x-dbops-internal-token" not in headers


def test_expired_token_shows_session_ended(cognito, issuer, recorder):
    at = cognito(issuer.token("lakhan", ["PRIVILEGED"], iat=int(time.time()) - 7200, exp_in=3600))
    at.run()
    assert not at.exception
    assert _session_ended(at)
    assert not at.text_input
    assert "identity" not in at.session_state
    assert not recorder.requests  # nothing is called with a token the frontend already rejected


def test_missing_header_shows_session_ended(cognito):
    at = cognito(None)
    at.run()
    assert not at.exception
    assert _session_ended(at)
    assert not at.text_input


def test_401_shows_session_ended(cognito, issuer, recorder):
    """Review Focus 1: a service rejecting the token (e.g. revoked) ends the session, on every page."""
    recorder.status = 401
    at = cognito(issuer.token("lakhan", ["PRIVILEGED"]))
    at.run()
    assert not at.exception
    assert _session_ended(at)
    assert at.session_state["session_ended"] is True
    calls = len(recorder.requests)
    at.run()  # stays ended without calling the services again
    assert _session_ended(at) and len(recorder.requests) == calls


def _fleet_panel_alone():
    import streamlit as st
    from dbops_frontend.session import ENDED_KEY, session_ended_screen
    from dbops_frontend.views import fleet_panel

    if st.session_state.get(ENDED_KEY):
        session_ended_screen()
        st.stop()
    fleet_panel.render()  # a fragment: on its timed reruns no app-level handler is around it


def test_401_inside_fragment_ends_session(cognito, issuer, recorder):
    from dbops_frontend.auth import Role, User
    from dbops_frontend.session import SessionIdentity

    cognito(None)  # environment only
    recorder.status = 401
    token = issuer.token("lakhan", ["PRIVILEGED"])
    at = AppTest.from_function(_fleet_panel_alone, default_timeout=15)
    at.session_state["identity"] = SessionIdentity("lakhan", "lakhan", Role.PRIVILEGED, token)
    at.session_state["user"] = User("lakhan", "lakhan", Role.PRIVILEGED)
    at.run()
    assert not at.exception
    assert recorder.requests and at.session_state["session_ended"] is True
    assert _session_ended(at)


def _approvals_alone():
    import streamlit as st
    from dbops_frontend.session import ENDED_KEY, session_ended_screen
    from dbops_frontend.views import approvals

    if st.session_state.get(ENDED_KEY):
        session_ended_screen()
        st.stop()
    approvals.render()  # the confirm dialog reruns on its own: no app-level handler is around it


def test_401_on_execute_in_confirm_dialog_ends_session(cognito, issuer, recorder):
    """Approving right after a role change: the executor rejects the revoked token from inside the dialog."""
    from dbops_frontend.auth import Role, User
    from dbops_frontend.session import SessionIdentity

    cognito(None)  # environment only
    token = issuer.token("lakhan", ["PRIVILEGED"])
    at = AppTest.from_function(_approvals_alone, default_timeout=15)
    at.session_state["identity"] = SessionIdentity("lakhan", "lakhan", Role.PRIVILEGED, token)
    at.session_state["user"] = User("lakhan", "lakhan", Role.PRIVILEGED)
    at.run()
    at.button(key="approve_CR-0140").click().run()
    assert at.button(key="confirm_execute")
    recorder.status, recorder.reject_method = 401, "POST"
    at.button(key="confirm_execute").click().run()
    assert not at.exception
    assert at.session_state["session_ended"] is True
    assert _session_ended(at)


def test_401_from_client_raises_session_ended():
    from dbops_frontend.api.agent import AgentApi
    from dbops_frontend.api.base import ApiError, SessionEnded

    def handler(req):
        return httpx.Response(401, json=UNAUTHENTICATED)

    transport = httpx.MockTransport(handler)
    with pytest.raises(SessionEnded):
        AgentApi("http://a", "", "", bearer="tok", client=httpx.Client(transport=transport)).list_reports()
    with pytest.raises(ApiError) as e:  # local mode: unchanged
        AgentApi("http://a", "amit", "s", client=httpx.Client(transport=transport)).list_reports()
    assert e.value.status == 401


def test_no_role_shows_403_message(cognito, issuer, recorder):
    at = cognito(issuer.token("lakhan", []))
    at.run()
    assert not at.exception
    assert "Your account has no role, or more than one. Ask a DB Ops admin." in _texts(at)
    assert "pages" not in at.session_state and not recorder.requests


def test_auth_unavailable_offers_retry(cognito, issuer, monkeypatch):
    from dbops_core.auth import AuthConfig, TokenVerifier
    from dbops_frontend import session

    def down():
        raise OSError("no route to Cognito")

    cfg = AuthConfig.from_env({"AUTH_MODE": "cognito", "COGNITO_USER_POOL_ID": issuer.pool_id,
                               "COGNITO_APP_CLIENT_ID": issuer.client_id, "COGNITO_REGION": issuer.region})
    monkeypatch.setattr(session, "_VERIFIERS", {session.verifier_key(cfg): TokenVerifier(cfg, fetch_jwks=down)})
    at = cognito(issuer.token("lakhan", ["PRIVILEGED"]))
    at.run()
    assert not at.exception
    assert "Sign-in can't be checked right now" in _texts(at)
    assert [b.label for b in at.button] == ["Retry"]
    assert "identity" not in at.session_state


def test_logout_links_to_logout_path(cognito, issuer):
    at = cognito(issuer.token("amit", ["READ"]))
    at.run()
    assert not at.exception
    assert not [b for b in at.sidebar.button if b.label == "Log out"]
    logout = [m.value for m in at.sidebar.markdown if 'href="/logout"' in m.value]
    assert logout and 'target="_self"' in logout[0] and "Log out" in logout[0]


def test_token_read_once_per_session(cognito, issuer, monkeypatch):
    at = cognito(issuer.token("lakhan", ["PRIVILEGED"]))
    at.run()
    other = {HEADER: issuer.token("amit", ["READ"])}
    monkeypatch.setattr(ContextProxy, "headers", property(lambda self: other))
    at.run()
    assert at.session_state["identity"].username == "lakhan"


def test_verifier_built_once_per_process(monkeypatch, issuer):
    from dbops_core.auth import AuthConfig
    from dbops_frontend import session

    monkeypatch.setattr(session, "_VERIFIERS", {})
    cfg = AuthConfig.from_env({"AUTH_MODE": "cognito", "COGNITO_USER_POOL_ID": issuer.pool_id,
                               "COGNITO_APP_CLIENT_ID": issuer.client_id, "COGNITO_REGION": issuer.region})
    assert session.get_verifier(cfg) is session.get_verifier(cfg)


def test_cognito_settings_drop_service_token(monkeypatch, issuer):
    from dbops_frontend.config import load_settings

    monkeypatch.setenv("AUTH_MODE", "cognito")
    monkeypatch.setenv("COGNITO_USER_POOL_ID", issuer.pool_id)
    monkeypatch.setenv("COGNITO_APP_CLIENT_ID", issuer.client_id)
    monkeypatch.setenv("COGNITO_REGION", issuer.region)
    monkeypatch.setenv("DBOPS_SERVICE_TOKEN", "leaked")
    s = load_settings()
    assert (s.auth_mode, s.service_token) == ("cognito", "")


def test_local_mode_login_unchanged(shell, monkeypatch):
    monkeypatch.delenv("AUTH_MODE", raising=False)
    at = shell()
    at.run()
    assert not at.exception
    assert [t.label for t in at.text_input] == ["Username", "Password"]
    at.text_input(key="login_username").input("lakhan")
    at.text_input(key="login_password").input("pw")
    at.button[0].click().run()
    assert not at.exception
    assert at.session_state["user"].username == "lakhan"
    assert "identity" not in at.session_state
    assert any(b.label == "Log out" for b in at.sidebar.button)
