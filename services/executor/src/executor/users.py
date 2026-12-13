"""User directory (Cognito) and the admin rules behind /admin/users* (spec §5.5, §5.7, §5.8).

`CognitoDirectory` wraps exactly the twelve Cognito actions the executor is granted. `UserAdmin` applies the rules:
usernames match USERNAME_RE, `409 self_change | last_admin | exists`. For disable and role change every read and
guard runs first, then the revocation row is written before the first Cognito mutation and again after the sign-out
(controller ruling R1), all under one process-wide lock (R4). Every action writes one audit row with tool "users"
and an empty database. No password or code ever reaches an error or audit row.
"""

from __future__ import annotations

import builtins
import logging
import re
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

import sqlalchemy as sa
from botocore.exceptions import BotoCoreError, ClientError
from dbops_core.audit import write_audit
from dbops_core.errors import ApiProblem
from dbops_core.identity import Caller, Role
from dbops_core.revocations import revoke

from executor.aws import readable as aws_readable

log = logging.getLogger(__name__)

USERNAME_RE = re.compile(r"^[a-z0-9._-]{3,32}$")
EMAIL_RE = re.compile(r'^[^@\s"\\]+@[^@\s"\\]+\.[^@\s"\\]+$')
ROLE_GROUPS = tuple(r.value for r in Role)
# Cognito's iat is whole seconds and its clock may differ from ours: the post-sign-out revocation is pushed this far
# ahead so a token minted during the change is still caught (controller ruling R1).
REVOCATION_MARGIN = timedelta(seconds=2)

# R4: the executor runs as a single task, so one process-wide lock makes "check last admin, then demote/disable"
# atomic across every UserAdmin instance (two admins demoting each other can't leave zero).
_ADMIN_LOCK = threading.Lock()

Status = Literal["enabled", "disabled", "must_change_password"]


@dataclass(frozen=True)
class AdminUser:
    username: str
    email: str
    role: Role | None
    status: Status
    mfa_enabled: bool
    created_at: datetime


# Cognito error codes -> our sentence. The raw Cognito message is never shown (it may echo input).
_SENTENCES = {
    "UserNotFoundException": "That user doesn't exist in the user pool.",
    "UsernameExistsException": "A user with that username already exists.",
    "AliasExistsException": "A user with that email already exists.",
    "InvalidParameterException": "Cognito rejected a value in the request.",
    "InvalidPasswordException": "Cognito rejected the password policy for this action.",
    "NotAuthorizedException": "Cognito doesn't allow this action for that user.",
    "UnsupportedUserStateException": "The user's current state doesn't allow this action.",
    "CodeDeliveryFailureException": "Cognito couldn't send the email.",
    "InvalidEmailRoleAccessPolicyException": "Cognito isn't allowed to send email.",
    "LimitExceededException": "A Cognito limit was reached; try again later.",
    "TooManyRequestsException": "Cognito is throttling requests; try again shortly.",
    "ResourceNotFoundException": "The user pool or group wasn't found.",
    "AccessDeniedException": "The executor's AWS role isn't allowed to do that.",
    "InternalErrorException": "Cognito had an internal error.",
}


class DirectoryError(ApiProblem):
    """A Cognito call failed: 502 directory_error with a readable message. `aws_code` is the Cognito error code."""

    def __init__(self, aws_code: str, message: str):
        super().__init__(502, "directory_error", message)
        self.aws_code = aws_code


def _directory_error(exc: Exception) -> DirectoryError:
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", "Unknown"))
        return DirectoryError(code, f"{code}: {_SENTENCES.get(code, 'Cognito reported an error.')}")
    return DirectoryError(type(exc).__name__, aws_readable(exc))


class Directory(Protocol):
    def list_users(self) -> builtins.list[dict]: ...
    def users_in_group(self, group: str) -> builtins.list[dict]: ...
    def get_user(self, username: str) -> dict | None: ...
    def groups_for_user(self, username: str) -> builtins.list[str]: ...
    def find_by_email(self, email: str) -> builtins.list[dict]: ...
    def create_user(self, username: str, email: str) -> None: ...
    def resend_invite(self, username: str) -> None: ...
    def add_to_group(self, username: str, group: str) -> None: ...
    def remove_from_group(self, username: str, group: str) -> None: ...
    def global_sign_out(self, username: str) -> None: ...
    def disable(self, username: str) -> None: ...
    def enable(self, username: str) -> None: ...
    def reset_password(self, username: str) -> None: ...
    def delete_software_token(self, username: str) -> None: ...


class CognitoDirectory:
    """The executor's Cognito grant, and nothing more. Every botocore failure becomes a DirectoryError; responses
    are reduced to what the admin page needs (never a temporary password)."""

    def __init__(self, client: Any, pool_id: str):
        self._client = client
        self._pool = pool_id

    def _call(self, op: str, **kw) -> dict:
        try:
            return getattr(self._client, op)(UserPoolId=self._pool, **kw)
        except (ClientError, BotoCoreError) as exc:
            err = _directory_error(exc)
            log.warning("cognito %s failed: %s", op, err.message)
            raise err from None

    def _pages(self, op: str, items_key: str, token_key: str, **kw) -> Iterator[dict]:
        token = None
        while True:
            page = self._call(op, **kw, **({token_key: token} if token else {}))
            yield from page.get(items_key, [])
            token = page.get(token_key)
            if not token:
                return

    # reads (ListUsers, ListUsersInGroup, AdminGetUser, AdminListGroupsForUser) ---------------
    def list_users(self) -> builtins.list[dict]:
        return list(self._pages("list_users", "Users", "PaginationToken"))

    def users_in_group(self, group: str) -> builtins.list[dict]:
        return list(self._pages("list_users_in_group", "Users", "NextToken", GroupName=group))

    def get_user(self, username: str) -> dict | None:
        try:
            return self._call("admin_get_user", Username=username)
        except DirectoryError as exc:
            if exc.aws_code == "UserNotFoundException":
                return None
            raise

    def groups_for_user(self, username: str) -> builtins.list[str]:
        return [g["GroupName"] for g in self._pages("admin_list_groups_for_user", "Groups", "NextToken",
                                                    Username=username)]

    def find_by_email(self, email: str) -> builtins.list[dict]:
        # The caller has rejected quotes and backslashes, so the filter can't be broken out of.
        return list(self._pages("list_users", "Users", "PaginationToken", Filter=f'email = "{email}"'))

    # writes -----------------------------------------------------------------------------------
    def create_user(self, username: str, email: str) -> None:
        self._call("admin_create_user", Username=username, DesiredDeliveryMediums=["EMAIL"],
                   UserAttributes=[{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"}])

    def resend_invite(self, username: str) -> None:
        self._call("admin_create_user", Username=username, MessageAction="RESEND", DesiredDeliveryMediums=["EMAIL"])

    def add_to_group(self, username: str, group: str) -> None:
        self._call("admin_add_user_to_group", Username=username, GroupName=group)

    def remove_from_group(self, username: str, group: str) -> None:
        self._call("admin_remove_user_from_group", Username=username, GroupName=group)

    def global_sign_out(self, username: str) -> None:
        self._call("admin_user_global_sign_out", Username=username)

    def disable(self, username: str) -> None:
        self._call("admin_disable_user", Username=username)

    def enable(self, username: str) -> None:
        self._call("admin_enable_user", Username=username)

    def reset_password(self, username: str) -> None:
        self._call("admin_reset_user_password", Username=username)

    def delete_software_token(self, username: str) -> None:
        self._call("admin_delete_software_token", Username=username)


def _attr(user: dict, name: str) -> str:
    for a in user.get("Attributes") or user.get("UserAttributes") or []:
        if a["Name"] == name:
            return a["Value"]
    return ""


def _status(user: dict) -> Status:
    if not user.get("Enabled", True):
        return "disabled"
    if user.get("UserStatus") in ("FORCE_CHANGE_PASSWORD", "RESET_REQUIRED"):
        return "must_change_password"
    return "enabled"


def _role(role: Role | str) -> Role:
    try:
        return Role(role)
    except ValueError:
        raise ApiProblem(400, "bad_request", f"Role must be one of {', '.join(ROLE_GROUPS)}") from None


def _not_found(username: str) -> ApiProblem:
    return ApiProblem(404, "not_found", f"No user named {username}")


def _check_username(username: str) -> None:
    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
        raise ApiProblem(400, "bad_request",
                         "Username must be 3-32 characters of lowercase letters, digits, '.', '_' or '-'")


class UserAdmin:
    def __init__(self, directory: Directory, engine: sa.Engine, clock: Callable[[], datetime]):
        self._dir = directory
        self._engine = engine
        self._clock = clock

    # helpers ----------------------------------------------------------------------------------
    def _audit(self, actor: Caller, action: str, detail: str, result: str = "ok") -> None:
        with self._engine.begin() as conn:
            write_audit(conn, ts=self._clock(), user=actor.username, action=action, result=result, tool="users",
                        database="", detail=detail)

    def _revoke(self, username: str, reason: str, at: datetime) -> None:
        with self._engine.begin() as conn:
            revoke(conn, username, reason, at)

    def _audited(self, actor: Caller, action: str, detail: str, work: Callable[[], str | None],
                 username: str | None = None) -> None:
        """Run `work`; write the one audit row: ok (with the detail `work` returns, if any) or error (a directory
        failure, with its readable message). Rejections (400/409) are not audited."""
        try:
            final = work()
        except DirectoryError as exc:
            if username is not None and exc.aws_code == "UserNotFoundException":
                raise _not_found(username) from None  # nothing happened to a user that doesn't exist: no audit row
            self._audit(actor, action, f"{detail}; failed: {exc.message}", result="error")
            raise
        self._audit(actor, action, final or detail)

    def _guard_last_admin(self, username: str) -> None:
        """409 last_admin when `username` is the only enabled member of PRIVILEGED."""
        members = self._dir.users_in_group(Role.PRIVILEGED.value)
        enabled = {m["Username"] for m in members if m.get("Enabled", True)}
        if username in enabled and len(enabled) <= 1:
            raise ApiProblem(409, "last_admin", f"{username} is the last enabled PRIVILEGED user")

    def _current_groups(self, username: str) -> builtins.list[str]:
        """The user's role groups; 404 not_found when the user doesn't exist."""
        try:
            return [g for g in self._dir.groups_for_user(username) if g in ROLE_GROUPS]
        except DirectoryError as exc:
            if exc.aws_code == "UserNotFoundException":
                raise _not_found(username) from None
            raise

    @staticmethod
    def _guard_self(actor: Caller, username: str, what: str) -> None:
        if actor.username == username:
            raise ApiProblem(409, "self_change", f"You can't {what} your own account")

    # reads ------------------------------------------------------------------------------------
    def list(self, actor: Caller | None = None) -> builtins.list[AdminUser]:
        users = self._dir.list_users()
        groups: dict[str, set[str]] = {}
        for group in ROLE_GROUPS:
            for member in self._dir.users_in_group(group):
                groups.setdefault(member["Username"], set()).add(group)
        out = []
        for u in users:
            name = u["Username"]
            mine = groups.get(name, set())
            detail = self._dir.get_user(name) or {}
            out.append(AdminUser(
                username=name, email=_attr(u, "email"),
                role=Role(next(iter(mine))) if len(mine) == 1 else None,
                status=_status(u),
                mfa_enabled="SOFTWARE_TOKEN_MFA" in (detail.get("UserMFASettingList") or []),
                created_at=u["UserCreateDate"]))
        return sorted(out, key=lambda a: a.username)

    def get(self, username: str) -> AdminUser:
        """One user as the admin page shows them; 404 not_found when the user doesn't exist."""
        _check_username(username)
        detail = self._dir.get_user(username)
        if detail is None:
            raise _not_found(username)
        mine = {g for g in self._dir.groups_for_user(username) if g in ROLE_GROUPS}
        return AdminUser(
            username=username, email=_attr(detail, "email"),
            role=Role(next(iter(mine))) if len(mine) == 1 else None, status=_status(detail),
            mfa_enabled="SOFTWARE_TOKEN_MFA" in (detail.get("UserMFASettingList") or []),
            created_at=detail["UserCreateDate"])

    # writes -----------------------------------------------------------------------------------
    def create(self, actor: Caller, username: str, email: str, role: Role) -> None:
        _check_username(username)
        if not isinstance(email, str) or not EMAIL_RE.fullmatch(email):
            raise ApiProblem(400, "bad_request", "Email isn't a valid address")
        role = _role(role)
        if self._dir.get_user(username) is not None:
            raise ApiProblem(409, "exists", f"The username {username} is already taken")
        if self._dir.find_by_email(email):
            raise ApiProblem(409, "exists", "That email already belongs to a user")

        def work() -> None:
            try:
                self._dir.create_user(username, email)
            except DirectoryError as exc:
                if exc.aws_code in ("UsernameExistsException", "AliasExistsException"):
                    raise ApiProblem(409, "exists", f"The username {username} or its email is already taken") \
                        from None
                raise
            # A failure here leaves a user with no group, which fails closed (403); change_role then sets it.
            self._dir.add_to_group(username, role.value)

        self._audited(actor, "user.created", f"user={username} role={role.value}", work)

    def change_role(self, actor: Caller, username: str, role: Role) -> None:
        """Reads and guards first; then revoke, add the new group, remove the old one(s), sign out, revoke again
        (R1). A failure part-way leaves two groups (fails closed with 403); calling again completes it. A refused
        or failed read never revokes."""
        _check_username(username)
        role = _role(role)
        self._guard_self(actor, username, "change the role of")
        old: builtins.list[str] = []

        def work() -> str:
            with _ADMIN_LOCK:  # R4: guard and mutation are one step, so two demotions can't both pass the guard
                old[:] = [g for g in self._current_groups(username) if g != role.value]
                if Role.PRIVILEGED.value in old:
                    self._guard_last_admin(username)
                self._revoke(username, "role_changed", self._clock())
                self._dir.add_to_group(username, role.value)
                for group in old:
                    self._dir.remove_from_group(username, group)
                self._dir.global_sign_out(username)
                self._revoke(username, "role_changed", self._clock() + REVOCATION_MARGIN)
            return f"user={username} role: {','.join(old) or '-'} -> {role.value}"

        self._audited(actor, "user.role_changed", f"user={username} new role={role.value}", work)

    def disable(self, actor: Caller, username: str) -> None:
        """Reads and guards first; then revoke, disable, sign out, revoke again (R1)."""
        _check_username(username)
        self._guard_self(actor, username, "disable")

        def work() -> None:
            with _ADMIN_LOCK:  # R4
                if self._dir.get_user(username) is None:
                    raise _not_found(username)
                self._guard_last_admin(username)
                self._revoke(username, "disabled", self._clock())
                self._dir.disable(username)
                self._dir.global_sign_out(username)
                self._revoke(username, "disabled", self._clock() + REVOCATION_MARGIN)

        self._audited(actor, "user.disabled", f"user={username}", work)

    def enable(self, actor: Caller, username: str) -> None:
        _check_username(username)
        self._audited(actor, "user.enabled", f"user={username}", lambda: self._dir.enable(username), username)

    def reset_password(self, actor: Caller, username: str) -> None:
        _check_username(username)
        self._audited(actor, "user.password_reset", f"user={username}", lambda: self._dir.reset_password(username), username)

    def reset_mfa(self, actor: Caller, username: str) -> None:
        _check_username(username)
        self._audited(actor, "user.mfa_reset", f"user={username}", lambda: self._dir.delete_software_token(username), username)

    def resend_invite(self, actor: Caller, username: str) -> None:
        _check_username(username)
        self._audited(actor, "user.invite_resent", f"user={username}", lambda: self._dir.resend_invite(username), username)
