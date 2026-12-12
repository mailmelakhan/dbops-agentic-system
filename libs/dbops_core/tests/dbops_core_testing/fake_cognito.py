"""In-memory Cognito user pool double for the executor's admin tests.

Only the twelve actions the executor is granted are modelled, with boto3's snake_case names and the real response
shapes. ``calls`` records ``(op, kwargs)``. ``fail_next(op, code)`` makes the next call of ``op`` raise a botocore
``ClientError``; ``fail_on_call(n, code)`` makes the nth call overall (1-based) raise. ``on_call`` runs before every
call (tests use it to advance a clock).
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from botocore.exceptions import ClientError

from dbops_core_testing.fakes_rds import _pascal

POOL_ID = "us-east-1_TestPool"
GROUPS = ("READ", "SAFE-WRITE", "PRIVILEGED")


def _error(op: str, code: str, message: str | None = None) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message or f"{code} (fake)"},
                        "ResponseMetadata": {"HTTPStatusCode": 400}}, _pascal(op))


@dataclass
class FakeUser:
    username: str
    email: str
    enabled: bool = True
    status: str = "CONFIRMED"
    mfa: bool = True
    groups: set[str] = field(default_factory=set)
    created: datetime = field(default_factory=lambda: datetime(2026, 12, 1, tzinfo=UTC))
    sign_outs: int = 0
    invites: int = 0
    password_resets: int = 0


class FakeCognito:
    def __init__(self, pool_id: str = POOL_ID, page_size: int = 2):
        self.pool_id = pool_id
        self.page_size = page_size
        self.users: dict[str, FakeUser] = {}
        self.calls: list[tuple[str, dict]] = []
        self.on_call: Callable[[str], None] | None = None
        self._fail: dict[str, list[str]] = {}
        self._fail_at: dict[int, str] = {}

    # test setup -------------------------------------------------------------------------------
    def add_user(self, username: str, email: str | None = None, *, groups: tuple[str, ...] = (), **kw) -> FakeUser:
        user = FakeUser(username, email or f"{username}@example.com", groups=set(groups), **kw)
        self.users[username] = user
        return user

    def fail_next(self, op: str, code: str) -> None:
        self._fail.setdefault(op, []).append(code)

    def fail_on_call(self, n: int, code: str) -> None:
        self._fail_at[n] = code

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]

    # plumbing ---------------------------------------------------------------------------------
    def _enter(self, op: str, kwargs: dict) -> None:
        assert kwargs.get("UserPoolId") == self.pool_id, f"{op}: wrong or missing UserPoolId"
        if self.on_call:
            self.on_call(op)
        self.calls.append((op, dict(kwargs)))
        code = self._fail_at.pop(len(self.calls), None)
        queue = self._fail.get(op)
        if code is None and queue:
            code = queue.pop(0)
        if code:
            raise _error(op, code)

    def _user(self, op: str, username: str) -> FakeUser:
        user = self.users.get(username)
        if user is None:
            raise _error(op, "UserNotFoundException", "User does not exist.")
        return user

    @staticmethod
    def _type(u: FakeUser) -> dict:
        return {"Username": u.username, "Enabled": u.enabled, "UserStatus": u.status,
                "UserCreateDate": u.created, "UserLastModifiedDate": u.created,
                "Attributes": [{"Name": "sub", "Value": f"sub-{u.username}"}, {"Name": "email", "Value": u.email},
                               {"Name": "email_verified", "Value": "true"}]}

    def _page(self, items: list, token: str | None, token_key: str, items_key: str) -> dict:
        start = int(token or 0)
        out: dict = {items_key: items[start:start + self.page_size]}
        if start + self.page_size < len(items):
            out[token_key] = str(start + self.page_size)
        return out

    # actions ----------------------------------------------------------------------------------
    def admin_create_user(self, **kw) -> dict:
        self._enter("admin_create_user", kw)
        username = kw["Username"]
        if kw.get("MessageAction") == "RESEND":
            user = self._user("admin_create_user", username)
            if user.status != "FORCE_CHANGE_PASSWORD":
                raise _error("admin_create_user", "UnsupportedUserStateException", "User is not in a resendable state")
            user.invites += 1
            return {"User": self._type(user)}
        if username in self.users:
            raise _error("admin_create_user", "UsernameExistsException", "User account already exists")
        attrs = {a["Name"]: a["Value"] for a in kw.get("UserAttributes", [])}
        user = self.add_user(username, attrs.get("email"), status="FORCE_CHANGE_PASSWORD", mfa=False,
                             created=datetime(2026, 12, 12, tzinfo=UTC))
        user.invites = 1
        return {"User": self._type(user)}

    def admin_add_user_to_group(self, **kw) -> dict:
        self._enter("admin_add_user_to_group", kw)
        assert kw["GroupName"] in GROUPS, kw["GroupName"]
        self._user("admin_add_user_to_group", kw["Username"]).groups.add(kw["GroupName"])
        return {}

    def admin_remove_user_from_group(self, **kw) -> dict:
        self._enter("admin_remove_user_from_group", kw)
        self._user("admin_remove_user_from_group", kw["Username"]).groups.discard(kw["GroupName"])
        return {}

    def admin_user_global_sign_out(self, **kw) -> dict:
        self._enter("admin_user_global_sign_out", kw)
        self._user("admin_user_global_sign_out", kw["Username"]).sign_outs += 1
        return {}

    def admin_disable_user(self, **kw) -> dict:
        self._enter("admin_disable_user", kw)
        self._user("admin_disable_user", kw["Username"]).enabled = False
        return {}

    def admin_enable_user(self, **kw) -> dict:
        self._enter("admin_enable_user", kw)
        self._user("admin_enable_user", kw["Username"]).enabled = True
        return {}

    def admin_reset_user_password(self, **kw) -> dict:
        self._enter("admin_reset_user_password", kw)
        self._user("admin_reset_user_password", kw["Username"]).password_resets += 1
        return {}

    def admin_delete_software_token(self, **kw) -> dict:
        self._enter("admin_delete_software_token", kw)
        self._user("admin_delete_software_token", kw["Username"]).mfa = False
        return {}

    def admin_get_user(self, **kw) -> dict:
        self._enter("admin_get_user", kw)
        u = self._user("admin_get_user", kw["Username"])
        t = self._type(u)
        out = {"Username": u.username, "UserAttributes": t["Attributes"], "UserCreateDate": u.created,
               "UserLastModifiedDate": u.created, "Enabled": u.enabled, "UserStatus": u.status}
        if u.mfa:
            out["UserMFASettingList"] = ["SOFTWARE_TOKEN_MFA"]
            out["PreferredMfaSetting"] = "SOFTWARE_TOKEN_MFA"
        return out

    def admin_list_groups_for_user(self, **kw) -> dict:
        self._enter("admin_list_groups_for_user", kw)
        u = self._user("admin_list_groups_for_user", kw["Username"])
        groups = [{"GroupName": g, "UserPoolId": self.pool_id} for g in sorted(u.groups)]
        return self._page(groups, kw.get("NextToken"), "NextToken", "Groups")

    def list_users_in_group(self, **kw) -> dict:
        self._enter("list_users_in_group", kw)
        if kw["GroupName"] not in GROUPS:
            raise _error("list_users_in_group", "ResourceNotFoundException", "Group not found.")
        members = [self._type(u) for n, u in sorted(self.users.items()) if kw["GroupName"] in u.groups]
        return self._page(members, kw.get("NextToken"), "NextToken", "Users")

    def list_users(self, **kw) -> dict:
        self._enter("list_users", kw)
        users = sorted(self.users.values(), key=lambda u: u.username)
        flt = kw.get("Filter")
        if flt:
            name, _, value = flt.partition(" = ")
            assert name == "email" and value.startswith('"') and value.endswith('"'), flt
            users = [u for u in users if u.email == value[1:-1]]
        return self._page([self._type(u) for u in users], kw.get("PaginationToken"), "PaginationToken", "Users")
