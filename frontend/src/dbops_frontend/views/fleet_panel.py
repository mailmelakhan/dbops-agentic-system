"""Fleet panel: every database, worst first, on the right of every page. Data from health-analytics only."""

import html
import time
from urllib.parse import quote

import streamlit as st

from dbops_frontend.api.base import ApiError, ServiceUnavailable
from dbops_frontend.clients import health_client
from dbops_frontend.fleet_status import attention_count, db_status, sort_fleet, status_reason, worst_status
from dbops_frontend.format import md_inline, plain_error, severity_badge_html, status_badge_html, storage_line
from dbops_frontend.session import ends_session_on_401
from dbops_frontend.views.common import api_error_banner, service_banner

OPEN_KEY = "fleet_open"
DOWN_KEY = "fleet_down_until"
TIMEOUT_S = 1.0  # the panel is drawn before every page: a hung service must not stall the page
BACKOFF_S = 10.0  # after health-analytics is unreachable, show the banner without calling again for this long
ALARM_STATE = {"ALARM": "⛔ ALARM", "OK": "✅ OK", "INSUFFICIENT_DATA": "⚠ INSUFFICIENT_DATA"}


def _safe_line(text) -> str:
    """AWS-derived text for unsafe_allow_html markdown: one line, HTML-escaped, markdown neutralised."""
    return md_inline(html.escape(" ".join(str(text).split())))


def _threshold(value) -> str:
    return "anomaly band" if value is None else f"threshold {md_inline(value)}"


def render_recommendations(identifier: str, db: dict) -> None:
    st.caption(f"Recommendations · {md_inline(identifier)}")
    if db.get("baseline_hours") is not None:
        st.caption(f"baseline building ({int(db['baseline_hours'])} h of 24)")
    if db.get("data_incomplete"):
        st.caption("some checks couldn't read AWS")
    try:
        recs = health_client(TIMEOUT_S).recommendations(identifier, region=db.get("region"), kind=db.get("kind"))
    except ServiceUnavailable:
        st.warning("Recommendations unavailable: health-analytics didn't respond.")
        return
    except ApiError as err:
        st.warning(plain_error(err))
        return
    if not recs:
        st.caption("No recommendations.")
    for r in recs:
        with st.container(border=True):
            evidence = "\n".join(f"- {_safe_line(e)}" for e in r["evidence"])
            st.markdown(f"{severity_badge_html(r['severity'])} **{_safe_line(r['title'])}**\n\n{evidence}",
                        unsafe_allow_html=True)
            st.caption(md_inline(r["suggested_action"]))


def render_alarms(identifier: str, region: str | None = None, kind: str | None = None) -> None:
    st.caption(f"Alarms · {md_inline(identifier)}")
    try:
        alarms = health_client(TIMEOUT_S).alarms(identifier, region=region, kind=kind)
    except ServiceUnavailable:
        service_banner("health-analytics")
        return
    except ApiError as err:
        st.warning(plain_error(err))
        return
    if not alarms:
        st.caption("No open alarms.")
    for a in alarms:
        st.markdown(f"{ALARM_STATE.get(a['state'], a['state'])} · **{md_inline(a['name'])}** · "
                    f"{md_inline(a['metric'])} {_threshold(a['threshold'])} · since {md_inline(a['since'])}")
        st.caption(md_inline(a["description"]))


SLOW_TOP = 3
TEXT_MAX = 80


def _per_call(ms) -> str:
    if ms is None:
        return "n/a"
    return f"{ms / 1000:.1f} s" if ms >= 1000 else f"{round(ms)} ms"


def _first_line(text) -> str:
    lines = [ln for ln in str(text).splitlines() if ln.strip()]
    line = " ".join(lines[0].split()) if lines else ""
    return line[:TEXT_MAX] + ("…" if len(line) > TEXT_MAX else "")


def render_slow_statements(identifier: str, region: str | None = None, kind: str | None = None) -> None:
    st.caption("Slow statements (last hour)")
    try:
        rows = health_client(TIMEOUT_S).fleet_slow_queries(identifier, region=region, kind=kind)["rows"]
    except ServiceUnavailable:
        st.caption("Slow statements unavailable: health-analytics didn't respond.")
        return
    except ApiError as err:
        st.caption(f"Slow statements unavailable: {md_inline(plain_error(err))}")
        return
    if not rows:
        st.caption("No slow statements.")
    for r in rows[:SLOW_TOP]:
        cps = r.get("calls_per_sec")
        calls = "n/a" if cps is None else round(cps * 3600)
        st.markdown(f"**{_per_call(r['avg_ms_per_call'])}** per call · {calls} calls · {_safe_line(_first_line(r['text']))}",
                    unsafe_allow_html=True)
    pages = st.session_state.get("pages")
    if pages and "slow_queries" in pages:
        st.page_link(pages["slow_queries"], label="All slow queries", query_params={"database": identifier})
    else:
        st.markdown(f"[All slow queries](slow-queries?database={quote(identifier, safe='')})")


def _num(value, fmt="{:.0f}") -> str:
    return "n/a" if value is None else fmt.format(value)


def render_sessions(db: dict) -> None:
    sessions = db.get("sessions")
    if not sessions:
        return
    prefixed = len(sessions) > 1 or db.get("kind") == "cluster"
    for s in sessions:
        if s.get("idle_in_txn_count") is None:
            txn = "idle in transaction n/a"
        else:
            txn = f"idle in transaction {_num(s['idle_in_txn_count'])} (longest {_num(s.get('idle_in_txn_max_seconds'))} s)"
        share = s.get("idle_share")
        pct = "n/a" if share is None else f"{round(share * 100)}%"
        line = f"Blocked {_num(s.get('blocked'))} · {txn} · idle {pct}"
        if prefixed:
            line = f"{_safe_line(s['instance'])} · {line}"
        reasons = s.get("unavailable_reasons") or {}
        help_text = "; ".join(f"{k}: {v}" for k, v in reasons.items()) or None
        st.caption(line, help=help_text)


def _row_id(db: dict) -> tuple[str, str, str]:
    """A fleet row's identity: identifiers repeat across regions, and an instance and a cluster may share one."""
    return (db.get("region") or "", db.get("kind") or "", db["identifier"])


def _toggle_open(row_id: tuple[str, str, str]) -> None:
    if st.session_state.get(OPEN_KEY) == row_id:
        st.session_state.pop(OPEN_KEY, None)
    else:
        st.session_state[OPEN_KEY] = row_id


@st.fragment(run_every=10)
@ends_session_on_401
def render() -> None:
    if time.monotonic() < st.session_state.get(DOWN_KEY, 0.0):
        service_banner("health-analytics")
        return
    try:
        fleet = health_client(TIMEOUT_S).fleet()
    except ServiceUnavailable:
        st.session_state[DOWN_KEY] = time.monotonic() + BACKOFF_S
        service_banner("health-analytics")
        return
    except ApiError as err:
        api_error_banner("health-analytics", err)
        return
    databases = fleet["databases"]
    if not databases:
        st.info("No databases yet.")
        return
    worst = worst_status(databases)
    st.markdown(f"**{attention_count(databases)} of {len(databases)} need attention** {status_badge_html(worst)}",
                unsafe_allow_html=True)
    st.caption(f"Data as of {fleet['as_of']}")
    for db in sort_fleet(databases):
        row_id = _row_id(db)
        region, kind, ident = row_id
        st.button(f"`{ident}`", key=f"fleet_row_{region}_{kind}_{ident}", width="stretch", on_click=_toggle_open,
                  args=(row_id,))
        st.markdown(f"{status_badge_html(db_status(db))} {_safe_line(status_reason(db))}", unsafe_allow_html=True)
        if st.session_state.get(OPEN_KEY) == row_id:
            with st.container(border=True):
                st.caption(storage_line(db["storage"]))
                render_alarms(ident, region=db.get("region"), kind=db.get("kind"))
                render_recommendations(ident, db)
                render_slow_statements(ident, region=db.get("region"), kind=db.get("kind"))
                render_sessions(db)
