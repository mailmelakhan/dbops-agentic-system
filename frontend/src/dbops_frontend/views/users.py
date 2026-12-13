"""Users: PRIVILEGED people manage users and roles through the executor's /admin/users endpoints (spec §5.5).

Built-in controls only; status and MFA are words, never colour alone. In local mode the list is read-only."""

import pandas as pd
import streamlit as st

from dbops_frontend.api.base import ApiError, ServiceUnavailable
from dbops_frontend.auth import Role
from dbops_frontend.clients import executor_client
from dbops_frontend.format import escape_md, plain_error
from dbops_frontend.session import ends_session_on_401, is_cognito

ROLES = [r.value for r in Role]
STATUS = {"enabled": "Enabled", "disabled": "Disabled", "must_change_password": "Must change password"}
COLUMNS = ["Username", "Email", "Role", "Status", "MFA", "Created"]
LOCAL_NOTICE = "User management runs in AWS (AUTH_MODE=cognito)"
# action -> (confirm title, what happens, past tense for the toast)
ACTIONS = {
    "disable": ("Disable", "They are signed out now and can't sign in until enabled again.", "disabled"),
    "enable": ("Enable", "They can sign in again.", "enabled"),
    "role": ("Change role", "They are signed out now and sign in again with the new role.", "role changed"),
    "reset_password": ("Reset password", "They must choose a new password at next sign-in.", "password reset"),
    "reset_mfa": ("Reset MFA", "They must set up their authenticator again at next sign-in.", "MFA reset"),
    "resend_invite": ("Resend invite", "A new invitation email is sent.", "invite resent"),
}


def error_text(err: ApiError) -> str:
    """409 last_admin and self_change carry the server's own sentence; everything else goes through plain_error."""
    if err.status == 409 and err.code in ("last_admin", "self_change"):
        return err.message
    return plain_error(err)


def _me() -> str:
    return st.session_state["user"].username


def _flash(kind: str, text: str) -> None:
    st.session_state["users_flash"] = (kind, text)


def _apply(call, ok_text: str) -> None:
    """Run one admin call; the outcome is flashed after the rerun, which also refreshes the list."""
    try:
        call()
    except ApiError as err:
        _flash("error", error_text(err))
    except ServiceUnavailable as err:
        _flash("error", f"{err.service} unavailable, so nothing was changed.")
    else:
        _flash("success", ok_text)
    st.rerun()


def _dispatch(username: str, action: str, role: str | None):
    api = executor_client()
    return {
        "disable": lambda: api.disable_user(username),
        "enable": lambda: api.enable_user(username),
        "role": lambda: api.change_role(username, role),
        "reset_password": lambda: api.reset_password(username),
        "reset_mfa": lambda: api.reset_mfa(username),
        "resend_invite": lambda: api.resend_invite(username),
    }[action]


def _close_confirm() -> None:
    st.session_state.pop("users_confirm", None)


def _current_role(username: str) -> str:
    try:
        return next((u["role"] or "No role" for u in executor_client().list_users() if u["username"] == username),
                    "unknown")
    except (ApiError, ServiceUnavailable):
        return "unknown"


def render_confirm(username: str, action: str, role: str | None) -> None:
    title, effect, past = ACTIONS[action]
    st.markdown(f"**User:** {escape_md(username)}")
    if action == "role":
        st.markdown(f"**Action:** {title}: {escape_md(_current_role(username))} to {escape_md(role)}")
    else:
        st.markdown(f"**Action:** {title}")
    st.caption(effect)
    left, right = st.columns(2)
    if left.button(title, key="users_confirm_yes", type="primary", width="stretch"):
        _close_confirm()
        what = f"role changed to {role}" if action == "role" else past
        _apply(_dispatch(username, action, role), f"{username}: {what}")
    if right.button("Cancel", key="users_confirm_no", width="stretch"):
        _close_confirm()
        st.rerun()


@st.dialog("Confirm", on_dismiss=_close_confirm)
@ends_session_on_401  # a dialog reruns on its own, like a fragment: no app-level handler is around it
def _confirm_dialog(confirm: dict) -> None:
    render_confirm(confirm["username"], confirm["action"], confirm["role"])


def _ask(username: str, action: str, role: str | None = None) -> None:
    st.session_state["users_confirm"] = {"username": username, "action": action, "role": role}


def _table(users: list[dict]) -> None:
    rows = [{
        "Username": u["username"], "Email": u["email"] or "", "Role": u["role"] or "No role",
        "Status": STATUS.get(u["status"], u["status"]), "MFA": "On" if u["mfa_enabled"] else "Off",
        "Created": (u["created_at"] or "")[:10],
    } for u in sorted(users, key=lambda u: u["username"])]
    st.dataframe(pd.DataFrame(rows, columns=COLUMNS), hide_index=True, width="stretch")


def _add_user() -> None:
    with st.expander("Add user"):
        username = st.text_input("Username", key="new_username", help="3-32 characters: a-z, 0-9, '.', '_' or '-'")
        email = st.text_input("Email", key="new_email")
        role = st.selectbox("Role", ROLES, key="new_role")
        if st.button("Create user", key="create_user", type="primary"):
            username, email = username.strip(), email.strip()
            if not username or not email:
                st.warning("Username and email are both needed.")
            else:
                _apply(lambda: executor_client().create_user(username, email, role),
                       f"{username} created; an invitation was emailed")


def _manage(user: dict) -> None:
    name = user["username"]
    mine = name == _me()
    with st.expander(f"Manage {name}" + (" (you)" if mine else "")):
        if mine:
            st.caption("This is your account: you can't change your own role or disable yourself.")
        else:
            pick = st.selectbox("Role", ROLES, index=ROLES.index(user["role"]) if user["role"] in ROLES else 0,
                                key=f"role_pick_{name}")
            if st.button("Change role", key=f"act_role_{name}", disabled=pick == user["role"]):
                _ask(name, "role", pick)
            if user["status"] == "disabled":
                if st.button("Enable", key=f"act_enable_{name}"):
                    _ask(name, "enable")
            elif st.button("Disable", key=f"act_disable_{name}"):
                _ask(name, "disable")
        if st.button("Reset password", key=f"act_reset_password_{name}"):
            _ask(name, "reset_password")
        if st.button("Reset MFA", key=f"act_reset_mfa_{name}"):
            _ask(name, "reset_mfa")
        if user["status"] == "must_change_password" and st.button("Resend invite", key=f"act_resend_invite_{name}"):
            _ask(name, "resend_invite")


def render() -> None:
    st.header("Users")
    if st.session_state["user"].role is not Role.PRIVILEGED:
        st.warning("Only PRIVILEGED users can manage users.")
        return
    flash = st.session_state.pop("users_flash", None)
    if flash:
        if flash[0] == "success":
            st.toast(flash[1], icon="✅")
        else:
            st.error(flash[1])
    try:
        users = executor_client().list_users()
    except ApiError as err:
        st.error(f"executor returned an error: {error_text(err)}")
        return
    except ServiceUnavailable:
        st.error("executor unavailable, showing nothing rather than stale data")
        return
    _table(users)
    if not is_cognito():
        st.info(LOCAL_NOTICE)
        return
    _add_user()
    for user in sorted(users, key=lambda u: u["username"]):
        _manage(user)
    confirm = st.session_state.get("users_confirm")
    if confirm:
        _confirm_dialog(confirm)
