"""DB Ops Streamlit entry point: sign-in gate, then st.navigation over the three pages beside the fleet panel."""

import streamlit as st
from dbops_frontend.api.base import SessionEnded
from dbops_frontend.layout import run_with_panel
from dbops_frontend.navigation import build_navigation, pending_count
from dbops_frontend.session import end_session, require_identity
from dbops_frontend.views import common, login

st.set_page_config(page_title="DB Ops", page_icon="🗄️", layout="wide")
common.inject_styles()

# cognito mode: draws the session-ended / no-role / unavailable screen and stops; local mode: None before login.
if require_identity() is None:
    login.render()
    st.stop()

common.sidebar_user()
try:
    run_with_panel(build_navigation(pending_count()).run)
except SessionEnded:  # cognito mode: a service rejected the token (expired or revoked), on any page
    end_session()
