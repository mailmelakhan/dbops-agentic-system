import pytest


@pytest.fixture
def users_view(view_app, monkeypatch):
    """The Users view in cognito mode (controls shown) unless local=True. The mock only knows the service token, so
    the mode is switched on the view's own check rather than through the environment."""

    def make(logged_in="lakhan", local=False, **kw):
        monkeypatch.setattr("dbops_frontend.views.users.is_cognito", lambda: not local)
        return view_app("users", logged_in=logged_in, **kw)

    return make


def test_page_hidden_for_non_privileged(shell):
    for who, expected in (("lakhan", True), ("geeta", False), ("amit", False)):
        at = shell(who)
        at.run()
        assert ("users" in at.session_state["pages"]) is expected
    at = shell("lakhan")
    at.run()
    assert list(at.session_state["pages"])[-1] == "users"


def test_view_refuses_non_privileged(users_view):
    at = users_view(logged_in="geeta")
    at.run()
    assert not at.dataframe
    assert any("PRIVILEGED" in w.value for w in at.warning)


def test_table_columns(users_view):
    at = users_view()
    at.run()
    assert not at.exception
    df = at.dataframe[0].value
    assert list(df.columns) == ["Username", "Email", "Role", "Status", "MFA", "Created"]
    assert list(df["Username"]) == ["amit", "ankit", "geeta", "lakhan"]
    row = df[df["Username"] == "amit"].iloc[0]
    assert (row["Role"], row["Status"], row["MFA"]) == ("READ", "Must change password", "Off")


def test_add_user_flow(users_view):
    at = users_view()
    at.run()
    at.text_input(key="new_username").set_value("newbie")
    at.text_input(key="new_email").set_value("newbie@example.com")
    at.selectbox(key="new_role").set_value("SAFE-WRITE")
    at.button(key="create_user").click().run()
    assert not at.exception
    assert "newbie" in list(at.dataframe[0].value["Username"])
    assert any("newbie" in t.value and "created" in t.value for t in at.toast)


def test_add_user_exists_error(users_view):
    at = users_view()
    at.run()
    at.text_input(key="new_username").set_value("amit")
    at.text_input(key="new_email").set_value("other@example.com")
    at.button(key="create_user").click().run()
    assert any("already taken" in e.value for e in at.error)


def test_confirm_dialog_repeats_user_and_action(users_view):
    at = users_view(func="render_confirm", args=("geeta", "disable", None))
    at.run()
    text = " ".join(m.value for m in at.markdown)
    assert "geeta" in text and "Disable" in text
    at.button(key="users_confirm_yes").click().run()
    assert not at.exception


def test_confirm_role_change_names_new_role(users_view):
    at = users_view(func="render_confirm", args=("geeta", "role", "READ"))
    at.run()
    text = " ".join(m.value for m in at.markdown)
    assert "geeta" in text and "SAFE\\-WRITE to READ" in text  # markdown-escaped, renders as SAFE-WRITE


def test_action_button_opens_confirm_then_applies(users_view):
    at = users_view()
    at.run()
    at.button(key="act_disable_geeta").click().run()
    assert at.session_state["users_confirm"] == {"username": "geeta", "action": "disable", "role": None}
    assert at.button(key="users_confirm_yes")


def test_self_row_has_no_disable_or_role_controls(users_view):
    at = users_view()
    at.run()
    keys = {b.key for b in at.button}
    assert "act_disable_geeta" in keys and "act_reset_mfa_geeta" in keys
    assert not any(k and k.endswith("_lakhan") and k.startswith(("act_disable", "act_role", "act_enable"))
                   for k in keys)
    assert "role_pick_lakhan" not in {s.key for s in at.selectbox}
    assert "role_pick_geeta" in {s.key for s in at.selectbox}


def test_last_admin_message_verbatim(users_view):
    from dbops_frontend.api.base import ApiError
    from dbops_frontend.views import users

    err = ApiError(409, "last_admin", "ankit is the last enabled PRIVILEGED user")
    assert users.error_text(err) == "ankit is the last enabled PRIVILEGED user"
    err = ApiError(409, "self_change", "You can't disable your own account")
    assert users.error_text(err) == "You can't disable your own account"


def test_409_last_admin_shown_plainly(users_view, mock_server):
    url = mock_server()
    at = users_view(base_url=url)
    at.run()
    # disable ankit; then ankit (still allowed to call) tries to disable lakhan, the last enabled admin.
    at.button(key="act_disable_ankit").click().run()
    at.button(key="users_confirm_yes").click().run()
    at2 = users_view(logged_in="ankit", base_url=url, session={})
    at2.run()
    at2.button(key="act_disable_lakhan").click().run()
    at2.button(key="users_confirm_yes").click().run()
    assert any("last enabled PRIVILEGED user" in e.value for e in at2.error)


def test_local_mode_readonly_notice(users_view):
    at = users_view(local=True)
    at.run()
    assert not at.exception
    assert any("User management runs in AWS (AUTH_MODE=cognito)" in i.value for i in at.info)
    assert len(at.dataframe[0].value) == 4
    assert not [b for b in at.button]
    assert not at.text_input

