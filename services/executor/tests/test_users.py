"""UserAdmin and CognitoDirectory against FakeCognito (spec §5.5, §5.7, §5.8; controller ruling R1)."""

import threading
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from dbops_core import revocations
from dbops_core.audit import query_audit
from dbops_core.auth import RevocationCache
from dbops_core.errors import ApiProblem
from dbops_core.identity import Caller, Role
from dbops_core.schema import audit
from dbops_core_testing.fake_cognito import POOL_ID, FakeCognito
from executor.users import AdminUser, CognitoDirectory, UserAdmin

T0 = datetime(2026, 12, 12, 9, 0, 0, tzinfo=UTC)
ADMIN = Caller("lakhan", Role.PRIVILEGED)


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self) -> datetime:
        return self.t

    def tick(self, _op: str = "") -> None:
        self.t += timedelta(seconds=1)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def fake(clock):
    f = FakeCognito()
    f.add_user("lakhan", groups=("PRIVILEGED",))
    f.add_user("ankit", groups=("PRIVILEGED",))
    f.add_user("geeta", groups=("SAFE-WRITE",))
    f.add_user("amit", groups=("READ",), mfa=False)
    f.on_call = clock.tick  # every Cognito call takes a second
    return f


@pytest.fixture
def admin(fake, engine, clock):
    return UserAdmin(CognitoDirectory(fake, POOL_ID), engine, clock)


def audits(engine) -> list[dict]:
    with engine.connect() as conn:
        return list(reversed(query_audit(conn, limit=200)["items"]))


def revoked(engine) -> dict[str, datetime]:
    with engine.connect() as conn:
        return revocations.load_all(conn)


def only_audit(engine, action: str, result: str = "ok") -> dict:
    rows = audits(engine)
    assert len(rows) == 1, rows
    row = rows[0]
    assert (row["action"], row["tool"], row["database"], row["user"], row["result"]) == \
        (action, "users", "", "lakhan", result)
    return row


def problem(exc_info) -> tuple[int, str]:
    return exc_info.value.status, exc_info.value.code


# list -----------------------------------------------------------------------------------------
def test_list_maps_role_status_and_mfa(admin, fake):
    fake.add_user("newbie", groups=("READ",), status="FORCE_CHANGE_PASSWORD", mfa=False)
    fake.add_user("gone", groups=("READ",), enabled=False)
    fake.add_user("both", groups=("READ", "PRIVILEGED"))
    users = {u.username: u for u in admin.list(ADMIN)}
    assert set(users) == {"lakhan", "ankit", "geeta", "amit", "newbie", "gone", "both"}
    assert users["geeta"] == AdminUser("geeta", "geeta@example.com", Role.SAFE_WRITE, "enabled", True,
                                       datetime(2026, 12, 1, tzinfo=UTC))
    assert users["amit"].mfa_enabled is False and users["amit"].role is Role.READ
    assert users["newbie"].status == "must_change_password"
    assert users["gone"].status == "disabled"
    assert users["both"].role is None  # two groups: no single role (fails closed at sign-in too)
    assert [u.username for u in admin.list(ADMIN)] == sorted(users)
    assert audits(admin._engine) == []  # reading writes no audit


def test_list_maps_reset_required_to_must_change_password(admin, fake):
    """After AdminResetUserPassword Cognito reports RESET_REQUIRED: the user can't sign in until they set a new
    password, so they are not shown as enabled (final review item 6)."""
    fake.add_user("reset", groups=("READ",), status="RESET_REQUIRED")
    users = {u.username: u for u in admin.list(ADMIN)}
    assert users["reset"].status == "must_change_password"


# create ---------------------------------------------------------------------------------------
def test_create(admin, fake, engine):
    admin.create(ADMIN, "newbie", "newbie@example.com", Role.SAFE_WRITE)
    assert fake.ops() == ["admin_get_user", "list_users", "admin_create_user", "admin_add_user_to_group"]
    create = fake.calls[2][1]
    assert create["Username"] == "newbie"
    assert create["DesiredDeliveryMediums"] == ["EMAIL"]
    assert {"Name": "email", "Value": "newbie@example.com"} in create["UserAttributes"]
    assert {"Name": "email_verified", "Value": "true"} in create["UserAttributes"]
    assert "MessageAction" not in create and "TemporaryPassword" not in create
    assert fake.calls[3][1] == {"UserPoolId": POOL_ID, "Username": "newbie", "GroupName": "SAFE-WRITE"}
    assert fake.users["newbie"].groups == {"SAFE-WRITE"}
    row = only_audit(engine, "user.created")
    assert "newbie" in row["detail"] and "SAFE-WRITE" in row["detail"]
    assert revoked(engine) == {}


def test_exists_409(admin, fake, engine):
    with pytest.raises(ApiProblem) as e:
        admin.create(ADMIN, "geeta", "other@example.com", Role.READ)
    assert problem(e) == (409, "exists")
    with pytest.raises(ApiProblem) as e:
        admin.create(ADMIN, "geeta2", "geeta@example.com", Role.READ)
    assert problem(e) == (409, "exists")
    assert "admin_create_user" not in fake.ops()
    # a race: the username appears between the check and the create
    fake.fail_next("admin_create_user", "UsernameExistsException")
    with pytest.raises(ApiProblem) as e:
        admin.create(ADMIN, "racer", "racer@example.com", Role.READ)
    assert problem(e) == (409, "exists")
    assert audits(engine) == []


@pytest.mark.parametrize("name", ["ab", "x" * 33, "Geeta", "a b", "a@b", "ünï", "", 'ab"c'])
def test_username_pattern_400(admin, fake, name):
    with pytest.raises(ApiProblem) as e:
        admin.create(ADMIN, name, "x@example.com", Role.READ)
    assert problem(e) == (400, "bad_request")
    for action in (admin.disable, admin.enable, admin.reset_password, admin.reset_mfa, admin.resend_invite):
        with pytest.raises(ApiProblem) as e:
            action(ADMIN, name)
        assert problem(e) == (400, "bad_request")
    with pytest.raises(ApiProblem) as e:
        admin.change_role(ADMIN, name, Role.READ)
    assert problem(e) == (400, "bad_request")
    assert fake.calls == []


def test_username_pattern_accepts_allowed_characters(admin, fake):
    admin.create(ADMIN, "a.b_c-9", "abc@example.com", Role.READ)
    assert "a.b_c-9" in fake.users


def test_create_rejects_bad_email(admin, fake):
    for email in ("", "nope", 'a"b@example.com', "a\\b@example.com"):
        with pytest.raises(ApiProblem) as e:
            admin.create(ADMIN, "newbie", email, Role.READ)
        assert problem(e) == (400, "bad_request")
    assert fake.calls == []


# change_role ----------------------------------------------------------------------------------
def test_change_role(admin, fake, engine, clock):
    admin.change_role(ADMIN, "geeta", Role.READ)
    assert fake.ops() == ["admin_list_groups_for_user", "admin_add_user_to_group", "admin_remove_user_from_group",
                          "admin_user_global_sign_out"]
    assert fake.calls[1][1]["GroupName"] == "READ"
    assert fake.calls[2][1]["GroupName"] == "SAFE-WRITE"
    assert fake.users["geeta"].groups == {"READ"} and fake.users["geeta"].sign_outs == 1
    row = only_audit(engine, "user.role_changed")
    assert "geeta" in row["detail"] and "SAFE-WRITE -> READ" in row["detail"]
    # R1: the final revocation is the post-sign-out time plus 2 s
    assert revoked(engine) == {"geeta": T0 + timedelta(seconds=4 + 2)}


def test_change_role_demoting_privileged_checks_last_admin(admin, fake, engine):
    admin.change_role(ADMIN, "ankit", Role.SAFE_WRITE)
    assert fake.ops() == ["admin_list_groups_for_user", "list_users_in_group", "admin_add_user_to_group",
                          "admin_remove_user_from_group", "admin_user_global_sign_out"]
    assert fake.users["ankit"].groups == {"SAFE-WRITE"}
    assert "PRIVILEGED -> SAFE-WRITE" in only_audit(engine, "user.role_changed")["detail"]


def test_self_change_409(admin, fake, engine):
    with pytest.raises(ApiProblem) as e:
        admin.change_role(ADMIN, "lakhan", Role.READ)
    assert problem(e) == (409, "self_change")
    with pytest.raises(ApiProblem) as e:
        admin.disable(ADMIN, "lakhan")
    assert problem(e) == (409, "self_change")
    assert fake.calls == []
    assert revoked(engine) == {} and audits(engine) == []


def test_last_admin_409(admin, fake, engine):
    # the acting admin's token is still valid but they are no longer an enabled PRIVILEGED member
    fake.users["lakhan"].enabled = False
    fake.add_user("zed", groups=("PRIVILEGED",), enabled=False)  # disabled members don't count
    with pytest.raises(ApiProblem) as e:
        admin.disable(ADMIN, "ankit")
    assert problem(e) == (409, "last_admin")
    with pytest.raises(ApiProblem) as e:
        admin.change_role(ADMIN, "ankit", Role.READ)
    assert problem(e) == (409, "last_admin")
    assert fake.users["ankit"].enabled and fake.users["ankit"].groups == {"PRIVILEGED"}
    assert not {"admin_disable_user", "admin_add_user_to_group", "admin_remove_user_from_group"} & set(fake.ops())
    assert audits(engine) == []
    assert revoked(engine) == {}  # a refused action never logs the target out
    # with one other enabled admin it is allowed
    fake.users["zed"].enabled = True
    admin.disable(ADMIN, "ankit")
    assert not fake.users["ankit"].enabled


def test_last_admin_counts_across_pages(admin, fake):
    fake.page_size = 1
    admin.disable(ADMIN, "ankit")  # lakhan is the other enabled admin, on the second page
    assert [kw.get("NextToken") for op, kw in fake.calls if op == "list_users_in_group"] == [None, "1"]


def test_promoting_to_privileged_skips_last_admin_check(admin, fake):
    admin.change_role(ADMIN, "amit", Role.PRIVILEGED)
    assert "list_users_in_group" not in fake.ops()
    assert fake.users["amit"].groups == {"PRIVILEGED"}


def test_role_change_partial_failure_fails_closed(admin, fake, engine):
    fake.fail_next("admin_remove_user_from_group", "InternalErrorException")
    with pytest.raises(ApiProblem) as e:
        admin.change_role(ADMIN, "geeta", Role.READ)
    assert problem(e) == (502, "directory_error")
    assert "InternalErrorException" in e.value.message
    assert fake.users["geeta"].groups == {"SAFE-WRITE", "READ"}  # two groups: sign-in gets 403
    assert "geeta" in revoked(engine)
    assert only_audit(engine, "user.role_changed", result="error")
    # a retry completes it
    admin.change_role(ADMIN, "geeta", Role.READ)
    assert fake.users["geeta"].groups == {"READ"} and fake.users["geeta"].sign_outs == 1
    rows = audits(engine)
    assert [(r["action"], r["result"]) for r in rows] == [("user.role_changed", "error"), ("user.role_changed", "ok")]
    assert "SAFE-WRITE -> READ" in rows[1]["detail"]


# disable / enable -----------------------------------------------------------------------------
def test_disable(admin, fake, engine):
    admin.disable(ADMIN, "geeta")
    assert fake.ops() == ["admin_get_user", "list_users_in_group", "admin_disable_user", "admin_user_global_sign_out"]
    assert not fake.users["geeta"].enabled and fake.users["geeta"].sign_outs == 1
    assert "geeta" in only_audit(engine, "user.disabled")["detail"]
    assert revoked(engine) == {"geeta": T0 + timedelta(seconds=4 + 2)}


def test_enable(admin, fake, engine):
    fake.users["geeta"].enabled = False
    admin.enable(ADMIN, "geeta")
    assert fake.ops() == ["admin_enable_user"]
    assert fake.calls[0][1] == {"UserPoolId": POOL_ID, "Username": "geeta"}
    assert fake.users["geeta"].enabled
    assert "geeta" in only_audit(engine, "user.enabled")["detail"]
    assert revoked(engine) == {}  # re-enabling never deletes a revocation row


def run(admin, action: str, username: str = "geeta", actor: Caller = ADMIN) -> None:
    if action == "disable":
        admin.disable(actor, username)
    else:
        admin.change_role(actor, username, Role.READ)


FIRST_MUTATION = {"disable": ("admin_disable_user", 2), "change_role": ("admin_add_user_to_group", 1)}


@pytest.mark.parametrize("action", ["disable", "change_role"])
def test_revocation_written_before_cognito(admin, fake, engine, action):
    op, reads = FIRST_MUTATION[action]
    fake.fail_next(op, "InternalErrorException")
    with pytest.raises(ApiProblem) as e:
        run(admin, action)
    assert problem(e) == (502, "directory_error")
    assert fake.ops()[-1] == op and len(fake.calls) == reads + 1
    assert fake.users["geeta"].enabled and fake.users["geeta"].groups == {"SAFE-WRITE"}
    # written after the reads (one second each), before the failed mutation
    assert revoked(engine) == {"geeta": T0 + timedelta(seconds=reads)}


@pytest.mark.parametrize("action", ["disable", "change_role"])
def test_failed_read_does_not_revoke(admin, fake, engine, action):
    fake.fail_on_call(1, "TooManyRequestsException")
    with pytest.raises(ApiProblem) as e:
        run(admin, action)
    assert problem(e) == (502, "directory_error")
    assert revoked(engine) == {}


@pytest.mark.parametrize("action", ["disable", "change_role"])
def test_nonexistent_user_404_does_not_revoke(admin, fake, engine, action):
    with pytest.raises(ApiProblem) as e:
        run(admin, action, username="nobody")
    assert problem(e) == (404, "not_found")
    assert revoked(engine) == {} and audits(engine) == []
    assert not {"admin_disable_user", "admin_add_user_to_group", "admin_user_global_sign_out"} & set(fake.ops())


@pytest.mark.parametrize("action", ["disable", "change_role"])
def test_concurrent_demotions_keep_one_admin(engine, clock, action):
    """R4: lakhan and ankit, the only two enabled admins, act on each other at the same moment. Without the lock
    both would pass the last-admin check; with it exactly one succeeds and the other gets 409 last_admin."""
    fake = FakeCognito()
    fake.add_user("lakhan", groups=("PRIVILEGED",))
    fake.add_user("ankit", groups=("PRIVILEGED",))
    checking, other_checked = threading.Event(), threading.Event()

    def hook(op: str) -> None:
        if op != "list_users_in_group":
            return
        if not checking.is_set():  # the first check waits for the other thread to check too (it can't, if locked)
            checking.set()
            other_checked.wait(timeout=0.5)
        else:
            other_checked.set()

    fake.on_call = hook
    outcomes: dict[str, object] = {}

    def act(actor: str, target: str) -> None:
        admin = UserAdmin(CognitoDirectory(fake, POOL_ID), engine, clock)  # separate instances share the lock
        try:
            run(admin, action, username=target, actor=Caller(actor, Role.PRIVILEGED))
            outcomes[actor] = "ok"
        except ApiProblem as exc:
            outcomes[actor] = exc.code

    threads = [threading.Thread(target=act, args=pair) for pair in (("lakhan", "ankit"), ("ankit", "lakhan"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(outcomes.values()) == ["last_admin", "ok"]
    enabled_admins = [u for u in fake.users.values() if u.enabled and "PRIVILEGED" in u.groups]
    assert len(enabled_admins) == 1


@pytest.mark.parametrize("action", ["disable", "change_role"])
def test_revocation_rewritten_after_sign_out(admin, fake, engine, clock, action):
    """R1: a token minted between the first revocation write and the sign-out is revoked; a fresh sign-in after
    the change is not."""
    seen: dict[str, datetime] = {}
    first_mutation = FIRST_MUTATION[action][0]

    def tick(op: str) -> None:
        if op == first_mutation:
            seen["first_write"] = revoked(engine)["geeta"]
        if op != "admin_user_global_sign_out":
            clock.tick()
        else:
            seen["before_sign_out"] = revoked(engine)["geeta"]
            clock.tick()
            seen["sign_out"] = clock.t

    fake.on_call = tick
    admin.disable(ADMIN, "geeta") if action == "disable" else admin.change_role(ADMIN, "geeta", Role.READ)
    final = revoked(engine)["geeta"]
    assert seen["before_sign_out"] == seen["first_write"] == T0 + timedelta(seconds=FIRST_MUTATION[action][1])
    assert final == seen["sign_out"] + timedelta(seconds=2)

    cache = RevocationCache(engine, load=revocations.load_all)
    minted_mid_change = seen["sign_out"] - timedelta(seconds=1)  # after the first write, before the sign-out
    assert seen["first_write"] < minted_mid_change
    assert cache.is_revoked("geeta", minted_mid_change)
    assert cache.is_revoked("geeta", seen["sign_out"] + timedelta(seconds=1))  # Cognito's clock a little behind
    assert not cache.is_revoked("geeta", final + timedelta(seconds=1))  # a fresh sign-in after the change


def test_disable_failure_after_first_write_still_revoked(admin, fake, engine):
    fake.fail_next("admin_user_global_sign_out", "TooManyRequestsException")
    with pytest.raises(ApiProblem) as e:
        admin.disable(ADMIN, "geeta")
    assert problem(e) == (502, "directory_error")
    assert revoked(engine) == {"geeta": T0 + timedelta(seconds=2)}  # the first write, after the two reads
    assert only_audit(engine, "user.disabled", result="error")


# reset password / MFA / resend invite --------------------------------------------------------
def test_reset_password(admin, fake, engine):
    admin.reset_password(ADMIN, "geeta")
    assert fake.calls == [("admin_reset_user_password", {"UserPoolId": POOL_ID, "Username": "geeta"})]
    assert "geeta" in only_audit(engine, "user.password_reset")["detail"]


def test_reset_mfa_uses_delete_software_token(admin, fake, engine):
    admin.reset_mfa(ADMIN, "geeta")
    assert fake.calls == [("admin_delete_software_token", {"UserPoolId": POOL_ID, "Username": "geeta"})]
    assert fake.users["geeta"].mfa is False
    assert "geeta" in only_audit(engine, "user.mfa_reset")["detail"]


def test_resend_invite(admin, fake, engine):
    fake.add_user("newbie", groups=("READ",), status="FORCE_CHANGE_PASSWORD", mfa=False)
    admin.resend_invite(ADMIN, "newbie")
    assert fake.calls == [("admin_create_user", {"UserPoolId": POOL_ID, "Username": "newbie",
                                                 "MessageAction": "RESEND", "DesiredDeliveryMediums": ["EMAIL"]})]
    assert fake.users["newbie"].invites == 1
    assert "newbie" in only_audit(engine, "user.invite_resent")["detail"]


# errors and secrets ---------------------------------------------------------------------------
def test_directory_error_is_readable_502(admin, fake, engine):
    fake.fail_next("admin_reset_user_password", "AccessDeniedException")
    with pytest.raises(ApiProblem) as e:
        admin.reset_password(ADMIN, "geeta")
    assert problem(e) == (502, "directory_error")
    assert e.value.message.startswith("AccessDeniedException: ")
    assert "(fake)" not in e.value.message  # the raw Cognito message is never passed on
    row = only_audit(engine, "user.password_reset", result="error")
    assert "AccessDeniedException" in row["detail"]


def test_list_error_is_502(admin, fake):
    fake.fail_next("list_users", "AccessDeniedException")
    with pytest.raises(ApiProblem) as e:
        admin.list(ADMIN)
    assert problem(e) == (502, "directory_error")


def test_audit_detail_has_no_secrets(admin, fake, engine):
    secret = "Sup3r$ecretTemp!"

    def leaky(**kw):  # Cognito's responses can carry a temporary password; none may reach the audit or errors
        fake._enter("admin_create_user", kw)
        return {"User": {"Username": kw["Username"]}, "TemporaryPassword": secret}

    admin.create(ADMIN, "newbie", "newbie@example.com", Role.READ)
    fake.add_user("invitee", status="FORCE_CHANGE_PASSWORD")
    fake.admin_create_user = leaky
    admin.resend_invite(ADMIN, "invitee")
    admin.reset_password(ADMIN, "geeta")
    admin.reset_mfa(ADMIN, "geeta")
    admin.change_role(ADMIN, "geeta", Role.READ)
    admin.disable(ADMIN, "geeta")
    admin.enable(ADMIN, "geeta")
    fake.fail_next("admin_reset_user_password", "InvalidPasswordException")
    with pytest.raises(ApiProblem) as e:
        admin.reset_password(ADMIN, "geeta")
    assert secret not in e.value.message
    with engine.connect() as conn:
        details = conn.execute(sa.select(audit.c.detail)).scalars().all()
    assert len(details) == 8
    for detail in details:
        assert secret not in detail
        assert "temporary" not in detail.lower()
        assert "(fake)" not in detail  # no raw Cognito message either


def test_unknown_role_400(admin, fake):
    with pytest.raises(ApiProblem) as e:
        admin.create(ADMIN, "newbie", "newbie@example.com", "ADMIN")
    assert problem(e) == (400, "bad_request")
    with pytest.raises(ApiProblem) as e:
        admin.change_role(ADMIN, "geeta", "ADMIN")
    assert problem(e) == (400, "bad_request")
    assert fake.calls == []
