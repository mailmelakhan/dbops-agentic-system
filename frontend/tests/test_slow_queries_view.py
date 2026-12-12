import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from dbops_frontend.api.agent import AgentApi
from dbops_frontend.views.slow_queries import KNOWN_LIMITS, level_label, rate, row_key

TOKEN = "test-token"  # conftest.TOKEN

ORDERS_SQL = ("SELECT o.*, c.name FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.status = ? "
              "ORDER BY o.created_at DESC LIMIT ?")
SHORTENED_KEY = "us-east-1|prod-analytics-db|9B8A7C6D5E4F3A2B"
LEGACY_KEY = "us-east-1|legacy-reports-db|D41D8CD98F00B204"


@pytest.fixture
def slow_view(view_app):
    def make(**kw):
        kw.setdefault("logged_in", "amit")
        return view_app("slow_queries", **kw)

    return make


@pytest.fixture
def stale_server():
    """A health-analytics stand-in whose every answer is 503 stale."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"error": {"code": "stale", "message": "last poll 2026-12-12T08:00:00Z"}}).encode()
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def table(at):
    return at.dataframe(key="slow_table").value


def test_page_lists_rows_with_window_and_as_of(slow_view):
    at = slow_view()
    at.run()
    assert not at.exception
    assert at.radio(key="slow_window").value == "24h"
    assert at.selectbox(key="slow_sort").value == "avg_ms_per_call"
    df = table(at)
    assert list(df.columns) == ["Level", "Database", "Users", "Avg time per call", "Calls/s", "Rows/call",
                                "Load share", "Statement"]
    assert len(df) == 6
    assert df["Database"].iloc[0].startswith("prod-orders-db-1") and df["Avg time per call"].iloc[0] == "6,240 ms"
    assert df["Statement"].iloc[0] == ORDERS_SQL
    captions = [c.value for c in at.caption]
    assert any(c.startswith("Data as of ") and " · window " in c for c in captions)


def test_window_and_sort_selectors_change_request(slow_view):
    at = slow_view()
    at.run()
    at.radio(key="slow_window").set_value("1h").run()
    df = table(at)
    assert len(df) == 4 and not any(d.startswith("legacy-reports-db") for d in df["Database"])
    at.selectbox(key="slow_sort").select("calls_per_sec").run()
    df = table(at)
    assert df["Database"].iloc[0] == "prod-analytics-db" and df["Calls/s"].iloc[0] == "140"


def test_row_expander_shows_full_text_waits_users_no_index(slow_view):
    at = slow_view()
    at.run()
    at.selectbox(key="slow_pick").select(SHORTENED_KEY).run()
    assert not at.exception
    assert [e.label for e in at.expander if e.label != "Known limits"] and len(at.expander) == 2
    code = at.code[0]
    assert code.value.startswith("SELECT date_trunc(?, created_at)") and code.proto.language == "sql"
    texts = [c.value for c in at.caption] + [m.value for m in at.markdown]
    assert "(text shortened by Performance Insights)" in texts
    assert any("CPU" in t and "70%" in t for t in texts)
    assert any("analytics_ro" in t and "90%" in t for t in texts)
    assert not any(t.startswith("⚠ Ran without an index") for t in texts)  # the details line, not Known limits
    at.selectbox(key="slow_pick").select(LEGACY_KEY).run()
    texts = [c.value for c in at.caption] + [m.value for m in at.markdown]
    assert any(t.startswith("⚠ Ran without an index") for t in texts)
    assert "(text shortened by Performance Insights)" not in texts


def test_unavailable_listed_below_table(slow_view):
    at = slow_view()
    at.run()
    text = "\n".join(m.value for m in at.markdown)
    assert "No slow-query data for:" in text
    assert "dev-mysql-db" in text and "Performance Insights is off" in text
    assert "staging-legacy-db" in text


def _reports(at, username="amit"):
    return [r["title"] for r in AgentApi(at.base_url, username, TOKEN).list_reports()]


def test_generate_report_for_selected_db_or_env(slow_view):
    at = slow_view()
    at.run()
    assert at.button(key="slow_report").disabled  # neither a database nor an env picked
    at.selectbox(key="slow_db").select("prod-orders-db").run()
    at.button(key="slow_report").click().run()
    assert not at.exception
    assert "Slow queries: prod-orders-db (24h)" in _reports(at)
    assert at.success and "Audit & reports" in at.success[0].value

    at.selectbox(key="slow_db").select("All").run()
    at.selectbox(key="slow_env").select("prod").run()
    at.radio(key="slow_window").set_value("1h").run()
    assert any("over 24 h" in c.value and "not 1 h" in c.value for c in at.caption)  # the 1 h window is reported over 24 h, and the page says so
    at.button(key="slow_report").click().run()
    assert "Slow queries: env prod (24h)" in _reports(at)

    at.radio(key="slow_window").set_value("7d").run()
    at.button(key="slow_report").click().run()
    assert "Slow queries: env prod (7d)" in _reports(at)


def test_stale_shows_unavailable_state(slow_view, stale_server):
    at = slow_view(health_url=stale_server)
    at.run()
    assert not at.exception
    assert not at.dataframe
    assert any("Slow-query data unavailable" in w.value for w in at.warning)


def test_health_unreachable_banner(slow_view):
    at = slow_view(health_url="http://127.0.0.1:9")
    at.run()
    assert at.error[0].value == "health-analytics unavailable, showing nothing rather than stale data"


def test_level_word_not_colour_only(slow_view):
    assert level_label(6240.0) == "⛔ critical"
    assert level_label(5000.0) == "⛔ critical"
    assert level_label(1450.0) == "⚠ warning"
    assert level_label(1000.0) == "⚠ warning"
    assert level_label(980.0) == ""
    assert level_label(None) == ""
    at = slow_view()
    at.run()
    levels = table(at)["Level"].tolist()
    assert levels[:4] == ["⛔ critical", "⚠ warning", "⚠ warning", "⚠ warning"] and levels[4:] == ["", ""]
    at.selectbox(key="slow_pick").select("us-east-1|prod-orders-db-1|4A1F0C2B9D7E6F01").run()
    assert at.expander[0].label.startswith("⛔ critical")


def test_query_param_preselects_database(slow_view):
    at = slow_view()
    at.query_params["database"] = "prod-analytics-db"
    at.run()
    assert at.selectbox(key="slow_db").value == "prod-analytics-db"
    assert set(table(at)["Database"]) == {"prod-analytics-db"}


def test_row_key_includes_region():
    a = {"region": "us-east-1", "identifier": "orders", "statement_id": "S1"}
    b = {**a, "region": "eu-west-1"}
    assert row_key(a) != row_key(b) and row_key(a) == "us-east-1|orders|S1"


@pytest.mark.parametrize(("value", "shown"), [(140.0, "140"), (1234567.0, "1,234,567"), (0.25, "0.25"),
                                              (3e-05, "<0.001"), (0.0, "0"), (None, "—")])
def test_calls_per_sec_never_in_scientific_notation(value, shown):
    assert rate(value) == shown


def test_page_shows_known_limits_from_the_readme(slow_view):
    import re
    from pathlib import Path

    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text()
    part5 = readme.split("**Known limits**", 1)[1].split("\n## ", 1)[0]
    titles = re.findall(r"^- \*\*(.+?)\*\*", part5, flags=re.MULTILINE)
    assert titles and [t for t, _ in KNOWN_LIMITS] == titles
    at = slow_view()
    at.run()
    [limits] = [e for e in at.expander if e.label == "Known limits"]
    text = "\n".join(m.value for m in limits.markdown)
    assert all(t in text for t in titles)
