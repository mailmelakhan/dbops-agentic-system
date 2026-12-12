import re
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, field_validator

from mock_backend import changes
from mock_backend.clock import iso
from mock_backend.errors import ApiProblem
from mock_backend.identity import CallerDep, Role
from mock_backend.state import StateDep, now_of

router = APIRouter()


class ApproveBody(BaseModel):
    mode: Literal["now", "next_window"]
    override_reason: str | None = None


class ReasonBody(BaseModel):
    reason: str

    @field_validator("reason")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("a reason is required")
        return value.strip()


@router.post("/change-requests/{id}/approve", status_code=202)
def approve(id: str, body: ApproveBody, request: Request, caller: CallerDep, state: StateDep):
    with state.lock:
        return {"status": changes.approve(state, id, caller, now_of(request), body.mode, body.override_reason)}


@router.post("/change-requests/{id}/reject")
def reject(id: str, body: ReasonBody, request: Request, caller: CallerDep, state: StateDep):
    with state.lock:
        return {"status": changes.reject(state, id, caller, now_of(request), body.reason)}


@router.post("/change-requests/{id}/withdraw")
def withdraw(id: str, request: Request, caller: CallerDep, state: StateDep):
    with state.lock:
        return {"status": changes.withdraw(state, id, caller, now_of(request))}


@router.post("/change-requests/{id}/cancel", status_code=202)
def cancel(id: str, body: ReasonBody, request: Request, caller: CallerDep, state: StateDep):
    with state.lock:
        return {"status": changes.cancel(state, id, caller, now_of(request), body.reason)}


@router.post("/change-requests/{id}/retry-cleanup", status_code=202)
def retry_cleanup(id: str, request: Request, caller: CallerDep, state: StateDep):
    with state.lock:
        return {"status": changes.retry_cleanup(state, id, caller, now_of(request))}


# /admin/users*: an in-memory directory with the real rules (PRIVILEGED only; self_change, last_admin, exists)
USERNAME_RE = re.compile(r"^[a-z0-9._-]{3,32}$")
EMAIL_RE = re.compile(r'^[^@\s"\\]+@[^@\s"\\]+\.[^@\s"\\]+$')


class CreateUserBody(BaseModel):
    username: str
    email: str
    role: Role


class RoleBody(BaseModel):
    role: Role


def _admin(caller) -> None:
    if caller.role is not Role.PRIVILEGED:
        raise ApiProblem(403, "forbidden_role", "Only PRIVILEGED users can manage users")


def _user(state, username: str) -> dict:
    user = state.users.get(username)
    if user is None:
        raise ApiProblem(404, "not_found", f"No user named {username}")
    return user


def _last_admin(state, username: str) -> None:
    admins = [u for u in state.users.values() if u["role"] == "PRIVILEGED" and u["status"] != "disabled"]
    if len(admins) <= 1 and state.users[username] in admins:
        raise ApiProblem(409, "last_admin", f"{username} is the last enabled PRIVILEGED user")


def _not_self(caller, username: str, what: str) -> None:
    if caller.username == username:
        raise ApiProblem(409, "self_change", f"You can't {what} your own account")


@router.get("/admin/users")
def list_users(caller: CallerDep, state: StateDep):
    _admin(caller)
    with state.lock:
        return [dict(u) for _, u in sorted(state.users.items())]


@router.post("/admin/users")
def create_user(body: CreateUserBody, request: Request, caller: CallerDep, state: StateDep):
    _admin(caller)
    if not USERNAME_RE.fullmatch(body.username):
        raise ApiProblem(400, "bad_request", "Username must be 3-32 characters of lowercase letters, digits, '.', '_' or '-'")
    if not EMAIL_RE.fullmatch(body.email):
        raise ApiProblem(400, "bad_request", "Email isn't a valid address")
    with state.lock:
        if body.username in state.users or any(u["email"] == body.email for u in state.users.values()):
            raise ApiProblem(409, "exists", "That username or email is already taken")
        state.users[body.username] = {
            "username": body.username, "email": body.email, "role": body.role.value, "status": "must_change_password",
            "mfa_enabled": False, "created_at": iso(now_of(request))}
        return dict(state.users[body.username])


@router.post("/admin/users/{username}/role")
def change_role(username: str, body: RoleBody, request: Request, caller: CallerDep, state: StateDep):
    _admin(caller)
    _not_self(caller, username, "change the role of")
    with state.lock:
        user = _user(state, username)
        if user["role"] == "PRIVILEGED" and body.role is not Role.PRIVILEGED:
            _last_admin(state, username)
        user["role"] = body.role.value
        if username in request.app.state.roles:
            request.app.state.roles[username] = body.role
        return dict(user)


@router.post("/admin/users/{username}/disable")
def disable_user(username: str, caller: CallerDep, state: StateDep):
    _admin(caller)
    _not_self(caller, username, "disable")
    with state.lock:
        user = _user(state, username)
        _last_admin(state, username)
        user["status"] = "disabled"
        return dict(user)


@router.post("/admin/users/{username}/enable")
def enable_user(username: str, caller: CallerDep, state: StateDep):
    _admin(caller)
    with state.lock:
        user = _user(state, username)
        user["status"] = "enabled"
        return dict(user)


@router.post("/admin/users/{username}/reset-password")
def reset_password(username: str, caller: CallerDep, state: StateDep):
    _admin(caller)
    with state.lock:
        _user(state, username)
    return {}


@router.post("/admin/users/{username}/reset-mfa")
def reset_mfa(username: str, caller: CallerDep, state: StateDep):
    _admin(caller)
    with state.lock:
        _user(state, username)["mfa_enabled"] = False
    return {}


@router.post("/admin/users/{username}/resend-invite")
def resend_invite(username: str, caller: CallerDep, state: StateDep):
    _admin(caller)
    with state.lock:
        _user(state, username)
    return {}
