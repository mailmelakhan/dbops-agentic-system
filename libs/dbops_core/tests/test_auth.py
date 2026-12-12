import time
from datetime import UTC, datetime, timedelta
from unittest.mock import ANY

import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric import rsa
from dbops_core.auth import AuthConfig, AuthUnavailable, RevocationCache, TokenVerifier, VerifiedToken
from dbops_core.errors import ApiProblem
from dbops_core.identity import Role
from dbops_core_testing.fake_jwt import FakeIssuer

ROLE_MESSAGE = "Your account has no role, or more than one. Ask a DB Ops admin."


@pytest.fixture(scope="module")
def iss():
    return FakeIssuer("eu-west-1_TESTPOOL", "test-client", "eu-west-1")


def cfg_for(iss: FakeIssuer) -> AuthConfig:
    return AuthConfig(mode="cognito", pool_id=iss.pool_id, client_id=iss.client_id, region=iss.region,
                      internal_token=None)


@pytest.fixture
def v(iss):
    return TokenVerifier(cfg_for(iss), fetch_jwks=iss.jwks)


def assert_problem(exc_info, status, code):
    assert exc_info.value.status == status
    assert exc_info.value.code == code


def test_valid_token(iss, v):
    assert v.verify(iss.token("lakhan", ["PRIVILEGED"])) == VerifiedToken("lakhan", Role.PRIVILEGED, ANY)


def test_valid_token_issued_at_is_utc_from_iat(iss, v):
    iat = int(time.time()) - 100
    got = v.verify(iss.token("asha", ["SAFE-WRITE"], iat=iat))
    assert got.role is Role.SAFE_WRITE
    assert got.issued_at == datetime.fromtimestamp(iat, UTC)


@pytest.mark.parametrize("kw", [{"exp_in": -60}, {"token_use": "id"}, {"client_id": "other"}])
def test_bad_claims_401(iss, v, kw):
    with pytest.raises(ApiProblem) as e:
        v.verify(iss.token("lakhan", ["READ"], **kw))
    assert_problem(e, 401, "unauthenticated")


def test_failure_message_does_not_say_which_check(iss, v):
    msgs = set()
    for kw in [{"exp_in": -60}, {"token_use": "id"}, {"client_id": "other"}]:
        with pytest.raises(ApiProblem) as e:
            v.verify(iss.token("lakhan", ["READ"], **kw))
        msgs.add(e.value.message)
    assert len(msgs) == 1


def test_wrong_issuer_401(iss, v):
    with pytest.raises(ApiProblem) as e:
        v.verify(iss.token("lakhan", ["READ"], issuer="https://cognito-idp.eu-west-1.amazonaws.com/other_pool"))
    assert_problem(e, 401, "unauthenticated")


def test_bad_signature_401(iss, v):
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(ApiProblem) as e:
        v.verify(iss.token("lakhan", ["READ"], key=other_key))
    assert_problem(e, 401, "unauthenticated")


@pytest.mark.parametrize("token", ["", "garbage", "a.b.c"])
def test_malformed_token_401(v, token):
    with pytest.raises(ApiProblem) as e:
        v.verify(token)
    assert_problem(e, 401, "unauthenticated")


def test_hs256_token_rejected(iss, v):
    import jwt
    tok = jwt.encode({"iss": iss.issuer, "client_id": iss.client_id, "token_use": "access", "username": "x",
                      "cognito:groups": ["READ"], "iat": int(time.time()), "exp": int(time.time()) + 60},
                     "secret-secret-secret-secret-secret", algorithm="HS256", headers={"kid": iss.kid})
    with pytest.raises(ApiProblem) as e:
        v.verify(tok)
    assert_problem(e, 401, "unauthenticated")


def test_missing_username_401(iss, v):
    with pytest.raises(ApiProblem) as e:
        v.verify(iss.token("", ["READ"]))
    assert_problem(e, 401, "unauthenticated")


def test_leeway_30s(iss, v):
    assert v.verify(iss.token("lakhan", ["READ"], exp_in=-20)).username == "lakhan"
    with pytest.raises(ApiProblem) as e:
        v.verify(iss.token("lakhan", ["READ"], exp_in=-40))
    assert_problem(e, 401, "unauthenticated")


@pytest.mark.parametrize("groups", [[], ["READ", "PRIVILEGED"], ["admins"]])
def test_role_groups_403(iss, v, groups):
    with pytest.raises(ApiProblem) as e:
        v.verify(iss.token("lakhan", groups))
    assert_problem(e, 403, "forbidden")
    assert e.value.message == ROLE_MESSAGE


def test_other_groups_alongside_one_role_are_fine(iss, v):
    assert v.verify(iss.token("lakhan", ["READ", "admins"])).role is Role.READ


def test_jwks_is_cached(iss):
    calls = []

    def fetch():
        calls.append(1)
        return iss.jwks()

    v = TokenVerifier(cfg_for(iss), fetch_jwks=fetch)
    v.verify(iss.token("a", ["READ"]))
    v.verify(iss.token("b", ["READ"]))
    assert len(calls) == 1


def test_unknown_kid_refetches_once(iss):
    calls = []

    def fetch():
        calls.append(1)
        return iss.jwks()

    v = TokenVerifier(cfg_for(iss), fetch_jwks=fetch)
    with pytest.raises(ApiProblem) as e:
        v.verify(iss.token("lakhan", ["READ"], kid="rotated-kid"))
    assert_problem(e, 401, "unauthenticated")
    assert len(calls) == 2


def test_unknown_kid_found_after_refetch(iss):
    """Key rotation: the first JWKS lacks the new kid, the refetch has it."""
    rotated = FakeIssuer(iss.pool_id, iss.client_id, iss.region)
    rotated.kid = "new-kid"
    responses = [iss.jwks(), rotated.jwks()]
    v = TokenVerifier(cfg_for(iss), fetch_jwks=lambda: responses.pop(0))
    assert v.verify(rotated.token("lakhan", ["READ"])).username == "lakhan"


def test_jwks_unreachable_is_auth_unavailable(iss):
    def fetch():
        raise OSError("connection refused")

    v = TokenVerifier(cfg_for(iss), fetch_jwks=fetch)
    with pytest.raises(AuthUnavailable):
        v.verify(iss.token("lakhan", ["READ"]))


def test_jwks_refetch_unreachable_is_auth_unavailable(iss):
    """A cached JWKS without the kid, and the refetch fails: the service can't tell, so 503 not 401."""
    state = {"n": 0}

    def fetch():
        state["n"] += 1
        if state["n"] > 1:
            raise OSError("down")
        return iss.jwks()

    v = TokenVerifier(cfg_for(iss), fetch_jwks=fetch)
    v.verify(iss.token("lakhan", ["READ"]))
    with pytest.raises(AuthUnavailable):
        v.verify(iss.token("lakhan", ["READ"], kid="rotated-kid"))


def test_from_env_local_is_default():
    cfg = AuthConfig.from_env({})
    assert cfg.mode == "local"


def test_from_env_cognito():
    cfg = AuthConfig.from_env({"AUTH_MODE": "cognito", "COGNITO_USER_POOL_ID": "p", "COGNITO_APP_CLIENT_ID": "c",
                               "COGNITO_REGION": "eu-west-1", "DBOPS_INTERNAL_TOKEN": "t"})
    assert cfg == AuthConfig("cognito", "p", "c", "eu-west-1", "t")


@pytest.mark.parametrize("missing", ["COGNITO_USER_POOL_ID", "COGNITO_APP_CLIENT_ID", "COGNITO_REGION"])
def test_from_env_requires_cognito_vars(missing):
    env = {"AUTH_MODE": "cognito", "COGNITO_USER_POOL_ID": "p", "COGNITO_APP_CLIENT_ID": "c",
           "COGNITO_REGION": "eu-west-1"}
    env[missing] = ""
    with pytest.raises(RuntimeError, match=missing):
        AuthConfig.from_env(env)
    del env[missing]
    with pytest.raises(RuntimeError, match=missing):
        AuthConfig.from_env(env)


def test_from_env_rejects_unknown_mode():
    with pytest.raises(RuntimeError, match="AUTH_MODE"):
        AuthConfig.from_env({"AUTH_MODE": "magic"})


# --- revocation cache ---------------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def engine():
    return sa.create_engine("sqlite://")


T0 = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


def test_revocation_cache_refresh_and_stale(engine):
    clock = Clock()
    table: dict[str, datetime] = {}
    fail = {"on": False}

    def load(conn):
        assert isinstance(conn, sa.Connection)
        if fail["on"]:
            raise RuntimeError("db down")
        return dict(table)

    rc = RevocationCache(engine, load=load, clock=clock)
    assert rc.is_revoked("lakhan", T0) is False

    table["lakhan"] = T0 + timedelta(minutes=1)
    clock.t += 5  # not due yet: still the old copy
    assert rc.is_revoked("lakhan", T0) is False
    clock.t += 6  # 11 s since the last refresh: due
    assert rc.is_revoked("lakhan", T0) is True
    assert rc.is_revoked("lakhan", T0 + timedelta(minutes=2)) is False
    assert rc.is_revoked("other", T0) is False

    fail["on"] = True
    clock.t += 30  # refresh fails; keeps the last copy
    assert rc.is_revoked("lakhan", T0) is True
    clock.t += 29  # 59 s since the last success
    assert rc.is_revoked("lakhan", T0) is True
    clock.t += 2  # 61 s: stale
    with pytest.raises(AuthUnavailable):
        rc.is_revoked("lakhan", T0)
    with pytest.raises(AuthUnavailable):
        rc.is_revoked("other", T0)

    fail["on"] = False
    clock.t += 10  # next refresh is due and succeeds
    assert rc.is_revoked("other", T0) is False


def test_revocation_cache_first_load_failure_is_unavailable(engine):
    def load(conn):
        raise RuntimeError("db down")

    rc = RevocationCache(engine, load=load, clock=Clock())
    with pytest.raises(AuthUnavailable):
        rc.is_revoked("lakhan", T0)


def test_revocation_cache_does_not_reload_within_period(engine):
    clock = Clock()
    calls = []

    def load(conn):
        calls.append(1)
        return {}

    rc = RevocationCache(engine, load=load, clock=clock)
    for _ in range(5):
        rc.is_revoked("x", T0)
        clock.t += 1
    assert len(calls) == 1


def test_iat_equal_to_revoked_at_is_revoked(engine):
    rc = RevocationCache(engine, load=lambda conn: {"lakhan": T0}, clock=Clock())
    assert rc.is_revoked("lakhan", T0) is True
    assert rc.is_revoked("lakhan", T0 - timedelta(seconds=1)) is True
    assert rc.is_revoked("lakhan", T0 + timedelta(seconds=1)) is False


def test_naive_revoked_at_treated_as_utc(engine):
    """SQLite hands back naive datetimes; they are UTC."""
    rc = RevocationCache(engine, load=lambda conn: {"lakhan": T0.replace(tzinfo=None)}, clock=Clock())
    assert rc.is_revoked("lakhan", T0) is True
    assert rc.is_revoked("lakhan", T0 + timedelta(seconds=1)) is False
