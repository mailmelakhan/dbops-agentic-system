import streamlit as st

from dbops_frontend.api.base import ApiError
from dbops_frontend.format import plain_error, risk_badge_html
from dbops_frontend.session import is_cognito

_STYLES = """<style>
[data-testid="stMetricValue"], [data-testid="stTable"], [data-testid="stMarkdownContainer"] table {
  font-variant-numeric: tabular-nums;
}
/* The chat's scrolling history (views/chat.py) fills the window above the pinned input, like other chat apps.
   Streamlit puts the fixed height on a wrapper (as its flex-basis) that the area flexes to fill. */
div:has(> .st-key-chat_history) {
  flex: 0 0 auto !important;
  height: max(320px, calc(100vh - 310px)) !important;
}
</style>"""


def inject_styles() -> None:
    st.html(_STYLES)


def service_banner(service: str) -> None:
    st.error(f"{service} unavailable, showing nothing rather than stale data")


def api_error_banner(service: str, err: ApiError) -> None:
    st.error(f"{service} returned an error: {plain_error(err)}")


def risk_badge(tier: str) -> None:
    st.markdown(risk_badge_html(tier), unsafe_allow_html=True)


def sidebar_user() -> None:
    user = st.session_state["user"]
    with st.sidebar:
        st.markdown(f"**{user.display_name}** · {user.role}")
        if is_cognito():
            # /logout ends both the load balancer's and Cognito's sessions; same tab, not Streamlit's default new tab.
            st.markdown('<a href="/logout" target="_self">Log out</a>', unsafe_allow_html=True)
        elif st.button("Log out", key="logout"):
            st.session_state.clear()
            st.rerun()


def switch_to(page_key: str) -> None:
    pages = st.session_state.get("pages")
    if pages and page_key in pages:
        st.switch_page(pages[page_key])
