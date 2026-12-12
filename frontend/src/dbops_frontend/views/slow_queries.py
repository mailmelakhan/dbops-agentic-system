"""Slow queries: the fleet's slowest statements from Performance Insights, and a report to forward to app teams."""

import pandas as pd
import streamlit as st

from dbops_frontend.api.base import ApiError, ServiceUnavailable
from dbops_frontend.clients import health_client
from dbops_frontend.format import md_inline, plain_error
from dbops_frontend.views.common import api_error_banner, service_banner

TIMEOUT_S = 5.0
WINDOWS = {"1h": "1 h", "24h": "24 h", "7d": "7 d"}
REPORT_WINDOWS = ("24h", "7d")
SORTS = {"avg_ms_per_call": "Avg time per call", "load_share": "Load share", "calls_per_sec": "Calls per second"}
# config/health.yaml's health.thresholds.slow_query_ms; the frontend can't read the service config, keep in step.
SLOW_QUERY_MS = {"warning": 1000, "critical": 5000}
COLUMNS = ["Level", "Database", "Users", "Avg time per call", "Calls/s", "Rows/call", "Load share", "Statement"]
SHORTENED_MARKER = "(text shortened by Performance Insights)"
ALL = "All"
DASH = "—"
# Spec §12: the same list as the README's part 5 "Known limits" (a test keeps the titles in step).
KNOWN_LIMITS = [
    ("Shortened text.", ("Long statements show as much tokenized text as PI returns; the rest is not available "
                        "without reading raw SQL.")),
    ("Session signals are counts, not culprits.", ("The panel can say 12 sessions are blocked, but not which session "
                                                  "blocks them. The recommendation gives the DBA the query to run.")),
    ("Session signals reach the panel at the next poll", "(up to 5 min), not within seconds like CloudWatch alarms."),
    ("Averages, not single runs.", "A statement that is usually fast but sometimes takes 40 s shows its average."),
    ("Top 25 by load per window.", ("On a busy database a slow but rare statement can rank below the top 25 and be "
                                   "missed. Slow-query logs would catch it; they are out of scope.")),
    ("Engine support.", ("Per-statement stats need `pg_stat_statements` or `performance_schema` and a PI-supported "
                        "engine version and class.")),
    ("\"Ran without an index\" is not shown for MySQL.", ("AWS doesn't document a PI statistic for it, so it isn't "
                                                       "requested.")),
    ("Counter gaps on plain RDS (non-Aurora).", ("RDS PostgreSQL has no `db.state.idle_count`, so the idle share is "
     "unknown, and no `num_blocked_sessions`, so blocked sessions fall back to `blocked_transactions`. RDS MySQL and "
     "MariaDB have no `Threads_connected`, so the idle share is unknown. Aurora has these counters. Unknown values "
     "show as \"n/a\" with the reason.")),
    ("Performance Insights has moved into CloudWatch Database Insights.", ("The PI console reached end of life in "
     "2026 and PI users moved to Database Insights Standard; the PI API this part uses is still served.")),
]


def level_label(avg_ms: float | None) -> str:
    """The level word with its icon, so colour is never the only signal."""
    if avg_ms is None:
        return ""
    if avg_ms >= SLOW_QUERY_MS["critical"]:
        return "⛔ critical"
    if avg_ms >= SLOW_QUERY_MS["warning"]:
        return "⚠ warning"
    return ""


def _num(value, fmt: str) -> str:
    return DASH if value is None else format(value, fmt)


def rate(value) -> str:
    """Calls per second, fixed-point with thousands separators (never scientific notation); <0.001 for a rate that
    would round to zero."""
    if value is None:
        return DASH
    if 0 < value < 0.001:
        return "<0.001"
    text = f"{value:,.3f}".rstrip("0").rstrip(".")
    return text or "0"


def _ms(value) -> str:
    return DASH if value is None else f"{value:,.0f} ms"


def _share(value) -> str:
    return DASH if value is None else f"{value:.0%}"


def _database(row: dict) -> str:
    return f"{row['identifier']} ({row['cluster']})" if row.get("cluster") else row["identifier"]


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _users(row: dict) -> str:
    return ", ".join(f"{u['user']} {_share(u['share'])}" for u in row.get("users") or [])


def row_key(row: dict) -> str:
    """Unique per row: the same identifier and statement id can exist in two regions."""
    return f"{row['region']}|{row['identifier']}|{row['statement_id']}"


def slow_frame(rows: list[dict]) -> pd.DataFrame:
    data = [[level_label(r["avg_ms_per_call"]), _database(r), _users(r), _ms(r["avg_ms_per_call"]),
             rate(r["calls_per_sec"]), _num(r["rows_per_call"], ",.0f"), _share(r["load_share"]),
             _first_line(r["text"])] for r in rows]
    return pd.DataFrame(data, columns=COLUMNS)


# ---- filters -------------------------------------------------------------------------------------------------


def _preselect_from_query() -> None:
    """?database=<identifier> pre-selects the database filter once per distinct value (the panel links here)."""
    wanted = st.query_params.get("database")
    if wanted and st.session_state.get("slow_db_query") != wanted:
        st.session_state["slow_db_query"] = wanted
        st.session_state["slow_db"] = wanted


def _choice(col, label: str, options: list[str], key: str) -> str | None:
    current = st.session_state.get(key)
    if current not in (None, ALL, *options):
        options = [*options, current]
    value = col.selectbox(label, [ALL, *options], key=key)
    return None if value in (None, ALL) else value


def _filters(fleet: list[dict]) -> dict:
    top = st.columns([2, 2])
    window = top[0].radio("Window", list(WINDOWS), format_func=WINDOWS.get, key="slow_window", horizontal=True,
                          index=1)
    sort = top[1].selectbox("Sort by", list(SORTS), format_func=SORTS.get, key="slow_sort")
    cols = st.columns(4)
    env = _choice(cols[0], "Env", sorted({d["env"] for d in fleet}), "slow_env")
    engine = _choice(cols[1], "Engine", sorted({d["engine"] for d in fleet}), "slow_engine")
    region = _choice(cols[2], "Region", sorted({d["region"] for d in fleet}), "slow_region")
    database = _choice(cols[3], "Database", sorted({d["identifier"] for d in fleet}), "slow_db")
    return {"window": window or "24h", "sort": sort or "avg_ms_per_call", "env": env, "engine": engine,
            "region": region, "identifier": database}


# ---- details and report --------------------------------------------------------------------------------------


def _pick(rows: list[dict], selected_rows: list[int]) -> dict | None:
    by_key = {row_key(r): r for r in rows}
    seen = tuple(selected_rows)
    if seen != st.session_state.get("slow_table_seen"):
        st.session_state["slow_table_seen"] = seen
        if selected_rows and selected_rows[0] < len(rows):
            st.session_state["slow_pick"] = row_key(rows[selected_rows[0]])
    if st.session_state.get("slow_pick") not in by_key:
        st.session_state.pop("slow_pick", None)

    def label(key: str) -> str:
        r = by_key[key]
        return f"{_database(r)} · {_ms(r['avg_ms_per_call'])} · {_first_line(r['text'])[:80]}"

    key = st.selectbox("Statement details", list(by_key), format_func=label, index=None, key="slow_pick",
                       placeholder="Select a row in the table, or pick a statement here")
    return by_key.get(key)


def _details(row: dict) -> None:
    level = level_label(row["avg_ms_per_call"])
    title = f"{md_inline(_database(row))} · statement {md_inline(row['statement_id'])}"
    with st.expander(f"{level} · {title}" if level else title, expanded=True):
        st.code(row["text"], language="sql")
        if row.get("shortened"):
            st.caption(SHORTENED_MARKER)
        st.markdown(f"Avg time per call **{_ms(row['avg_ms_per_call'])}** · calls/s "
                    f"**{rate(row['calls_per_sec'])}** · rows/call **{_num(row['rows_per_call'], ',.0f')}** "
                    f"· load share **{_share(row['load_share'])}**")
        waits = ", ".join(f"{md_inline(w['wait_event'])} {_share(w['share'])}" for w in row.get("waits") or [])
        users = ", ".join(f"{md_inline(u['user'])} {_share(u['share'])}" for u in row.get("users") or [])
        st.markdown(f"Waits: {waits or DASH}")
        st.markdown(f"Users: {users or DASH}")
        if row.get("no_index_used"):
            st.markdown(f"⚠ Ran without an index ({row['no_index_used']:g} per call)")
        st.caption(f"{md_inline(row['engine'])} · {md_inline(row['env'])} · {md_inline(row['region'])} · "
                   f"first seen {md_inline(row['first_seen'])} · last seen {md_inline(row['last_seen'])}")


def _unavailable(items: list[dict]) -> None:
    if not items:
        return
    lines = "\n".join(f"- {md_inline(u['identifier'])} ({md_inline(u['region'])}): {md_inline(u['reason'])}"
                      for u in items)
    st.markdown(f"No slow-query data for:\n{lines}")


def _report(filters: dict, fleet: list[dict]) -> None:
    identifier, env = filters["identifier"], filters["env"]
    window = filters["window"] if filters["window"] in REPORT_WINDOWS else "24h"
    if identifier:
        target = f"database {md_inline(identifier)}"
    elif env:
        target = f"env {md_inline(env)}"
    else:
        target = None
    clicked = st.button("Generate report", key="slow_report", disabled=target is None)
    if target is None:
        st.caption("Pick a database or an env to generate a report.")
    else:
        note = f" (reports cover 24 h or 7 d, not {WINDOWS[filters['window']]})" if window != filters["window"] else ""
        st.caption(f"The report covers {target} over {WINDOWS[window]}{note}.")
    if not clicked:
        return
    row = next((d for d in fleet if d["identifier"] == identifier
                and filters["region"] in (None, d["region"])), None) if identifier else None
    try:
        report_id = health_client(TIMEOUT_S).start_slow_query_report(
            identifier=identifier, region=row["region"] if row else filters["region"],
            kind=row["kind"] if row else None, env=None if identifier else env, window=window)
    except ServiceUnavailable:
        service_banner("health-analytics")
        return
    except ApiError as err:
        st.warning(plain_error(err))
        return
    st.success(f"Report {report_id} is generating. It appears on Audit & reports.")
    pages = st.session_state.get("pages")
    if pages and "audit" in pages:
        st.page_link(pages["audit"], label="Open Audit & reports", icon="📜")


# ---- page ----------------------------------------------------------------------------------------------------


def _load(call):
    """One health-analytics read; None (after drawing the reason) when it is unreachable, stale or errors."""
    try:
        return call()
    except ServiceUnavailable:
        service_banner("health-analytics")
    except ApiError as err:
        if err.code == "stale":
            st.warning(f"Slow-query data unavailable: {plain_error(err)}. Showing nothing rather than stale data.")
        else:
            api_error_banner("health-analytics", err)
    return None


def render() -> None:
    st.header("Slow queries")
    st.caption("The slowest statements across the fleet, from Performance Insights. Statement text is tokenized "
               "(literals replaced by ?), and instances without Performance Insights are listed below the table.")
    _preselect_from_query()
    health = health_client(TIMEOUT_S)
    fleet = _load(lambda: health.fleet()["databases"])
    if fleet is None:
        return
    filters = _filters(fleet)
    query = {k: v for k, v in filters.items() if k not in ("window", "sort")}
    body = _load(lambda: health.slow_queries(window=filters["window"], sort=filters["sort"], **query))
    if body is None:
        return

    st.caption(f"Data as of {body['as_of']} · window {body['window_start']}–{body['window_end']}")
    rows = body["rows"]
    if rows:
        event = st.dataframe(slow_frame(rows), hide_index=True, width="stretch", key="slow_table",
                             on_select="rerun", selection_mode="single-row")
        picked = _pick(rows, list(event.selection.rows))
        if picked is not None:
            _details(picked)
    else:
        st.info("No slow statements match these filters in this window.")
    _unavailable(body["unavailable"])
    _report(filters, fleet)
    _known_limits()


def _known_limits() -> None:
    with st.expander("Known limits"):
        st.markdown("\n".join(f"- **{title}** {text}" for title, text in KNOWN_LIMITS))  # our own text, not AWS's
