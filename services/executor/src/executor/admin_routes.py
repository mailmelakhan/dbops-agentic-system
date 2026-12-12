"""/admin/users*: the user directory over HTTP, PRIVILEGED only (login design §5.5, §6).

AUTH_MODE=cognito uses UserAdmin on `app.state.user_admin`. In local mode the list reads users.yaml (read-only) and
every mutation is `409 local_mode`.
"""

import yaml
from dbops_core.db import iso
from dbops_core.errors import ApiProblem
from dbops_core.identity import CallerDep, Role
from fastapi import APIRouter, Request
from pydantic import BaseModel

from executor.users import AdminUser, UserAdmin

router = APIRouter(prefix="/admin/users")


class CreateBody(BaseModel):
    username: str
    email: str
    role: Role


class RoleBody(BaseModel):
    role: Role


def _dump(u: AdminUser) -> dict:
    return {"username": u.username, "email": u.email, "role": u.role.value if u.role else None, "status": u.status,
            "mfa_enabled": u.mfa_enabled, "created_at": iso(u.created_at) if u.created_at else None}


def _admin(request: Request, caller) -> UserAdmin:
    """PRIVILEGED only; in local mode there is no directory, so mutations are refused."""
    if caller.role is not Role.PRIVILEGED:
        raise ApiProblem(403, "forbidden_role", "Only PRIVILEGED users can manage users")
    admin = getattr(request.app.state, "user_admin", None)
    if admin is None:
        raise ApiProblem(409, "local_mode", "User management runs in AWS (AUTH_MODE=cognito)")
    return admin


@router.get("")
def list_users(request: Request, caller: CallerDep):
    if caller.role is not Role.PRIVILEGED:
        raise ApiProblem(403, "forbidden_role", "Only PRIVILEGED users can manage users")
    admin = getattr(request.app.state, "user_admin", None)
    if admin is not None:
        return [_dump(u) for u in admin.list(caller)]
    users = yaml.safe_load(request.app.state.settings.users_file.read_text()).get("users") or []
    return [{"username": u["username"], "email": "", "role": u["role"], "status": "enabled", "mfa_enabled": False,
             "created_at": None} for u in sorted(users, key=lambda u: u["username"])]


@router.post("")
def create_user(body: CreateBody, request: Request, caller: CallerDep):
    admin = _admin(request, caller)
    admin.create(caller, body.username, body.email, body.role)
    return _dump(admin.get(body.username))


@router.post("/{username}/role")
def change_role(username: str, body: RoleBody, request: Request, caller: CallerDep):
    admin = _admin(request, caller)
    admin.change_role(caller, username, body.role)
    return _dump(admin.get(username))


@router.post("/{username}/disable")
def disable(username: str, request: Request, caller: CallerDep):
    admin = _admin(request, caller)
    admin.disable(caller, username)
    return _dump(admin.get(username))


@router.post("/{username}/enable")
def enable(username: str, request: Request, caller: CallerDep):
    admin = _admin(request, caller)
    admin.enable(caller, username)
    return _dump(admin.get(username))


@router.post("/{username}/reset-password")
def reset_password(username: str, request: Request, caller: CallerDep):
    _admin(request, caller).reset_password(caller, username)
    return {}


@router.post("/{username}/reset-mfa")
def reset_mfa(username: str, request: Request, caller: CallerDep):
    _admin(request, caller).reset_mfa(caller, username)
    return {}


@router.post("/{username}/resend-invite")
def resend_invite(username: str, request: Request, caller: CallerDep):
    _admin(request, caller).resend_invite(caller, username)
    return {}
