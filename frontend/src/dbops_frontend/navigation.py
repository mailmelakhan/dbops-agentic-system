import streamlit as st

from dbops_frontend.api.agent import AgentApi
from dbops_frontend.api.base import ApiError, ServiceUnavailable
from dbops_frontend.auth import Role
from dbops_frontend.config import load_settings
from dbops_frontend.session import bearer_token
from dbops_frontend.views import approvals, audit_reports, chat, slow_queries, users


def approvals_title(pending: int) -> str:
    return f"Approvals ({pending})" if pending else "Approvals"


@st.cache_data(ttl=5, show_spinner=False)
def _pending_count(username: str, agent_url: str, token: str, bearer: str | None = None) -> int:
    return len(AgentApi(agent_url, username, token, bearer=bearer).list_change_requests(["pending"]))


def pending_count() -> int:
    s = load_settings()
    try:
        return _pending_count(st.session_state["user"].username, s.agent_api_url, s.service_token, bearer_token())
    except (ServiceUnavailable, ApiError):  # SessionEnded is neither: it reaches the app's handler
        return 0


def build_navigation(pending: int):
    pages = {
        "chat": st.Page(chat.render, title="Chat", icon="💬", url_path="chat", default=True),
        "approvals": st.Page(approvals.render, title=approvals_title(pending), icon="✅", url_path="approvals"),
        "slow_queries": st.Page(slow_queries.render, title="Slow queries", icon="🐢", url_path="slow-queries"),
        "audit": st.Page(audit_reports.render, title="Audit & reports", icon="📜", url_path="audit"),
    }
    user = st.session_state.get("user")
    if user is not None and user.role is Role.PRIVILEGED:
        pages["users"] = st.Page(users.render, title="Users", icon="👥", url_path="users")
    st.session_state["pages"] = pages
    return st.navigation(list(pages.values()))
