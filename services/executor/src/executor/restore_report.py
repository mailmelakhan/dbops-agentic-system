"""The restore_test report (spec 7.4): what was restored, from what, how each step went, the events read, the
outcome and the cleanup result. `build` renders md and csv from the CR and the four step states."""

import csv
import io

STEPS = ("restoring", "available", "verified", "cleaned_up")
CLEANUP_LABEL = {"cleaned": "cleaned up", "stuck": "stuck"}


def outcome(states: list[dict]) -> tuple[str, str | None]:
    """(test outcome, reason): `verified` decides; a step that failed before it means the test failed."""
    verified = states[2] if len(states) > 2 else {}
    if verified.get("test_outcome") == "passed":
        return "passed", None
    if verified.get("test_outcome") == "failed":
        return "failed", verified.get("test_reason")
    failed = next((s["failed"] for s in states[:3] if s.get("failed")), None)
    return "failed", failed["reason"] if failed else "The restore test didn't finish"


def temporary_identifiers(cr: dict) -> list[str]:
    temp = cr["params"]["temporary_identifier"]
    if cr["database"]["kind"] == "cluster":
        return [f"cluster {temp}", f"instance {temp}"]
    return [f"instance {temp}"]


def _step_rows(states: list[dict]) -> list[dict]:
    rows = []
    for name, state in zip(STEPS, list(states) + [{}] * (len(STEPS) - len(states)), strict=True):
        failed = state.get("failed")
        if failed:
            status, ended, detail = "failed", failed.get("at"), failed.get("reason")
        elif state.get("done_at"):
            status, ended, detail = "done", state["done_at"], (state.get("result") or {}).get("message")
        else:
            status, ended, detail = ("started" if state.get("started_at") else "not run"), None, None
        rows.append({"step": name, "status": status, "started_at": state.get("started_at"), "ended_at": ended,
                     "detail": detail})
    return rows


def _summary(cr: dict, states: list[dict]) -> list[tuple[str, str]]:
    test, reason = outcome(states)
    cleanup = states[3] if len(states) > 3 else {}
    params = cr["params"]
    rows = [("change request", cr["id"]),
            ("source", f"{cr['database']['identifier']} ({cr['database']['kind']}, {cr['database']['region']})"),
            ("snapshot", params["source_snapshot"]),
            ("instance class", params["instance_class"]),
            ("temporary identifiers", "; ".join(temporary_identifiers(cr))),
            ("outcome", test)]
    if reason:
        rows.append(("outcome reason", reason))
    rows.append(("cleanup", CLEANUP_LABEL.get(cleanup.get("cleanup"), "not run")))
    if cleanup.get("cleanup_detail"):
        rows.append(("cleanup detail", cleanup["cleanup_detail"]))
    return rows


def _events(states: list[dict]) -> list[dict]:
    return (states[2] if len(states) > 2 else {}).get("events") or []


def _cell(value) -> str:
    return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")


def _md(cr: dict, states: list[dict]) -> str:
    lines = [f"# Restore test {cr['id']}", ""]
    lines += [f"- **{k}:** {_cell(v)}" for k, v in _summary(cr, states)]
    lines += ["", "## Steps", "", "| step | status | started | ended | detail |", "| --- | --- | --- | --- | --- |"]
    lines += [f"| {r['step']} | {r['status']} | {_cell(r['started_at'])} | {_cell(r['ended_at'])} | "
              f"{_cell(r['detail'])} |" for r in _step_rows(states)]
    lines += ["", "## Events read", ""]
    events = _events(states)
    if events:
        lines += ["| time | source | categories | message |", "| --- | --- | --- | --- |"]
        lines += [f"| {_cell(e['date'])} | {_cell(e['source'])} | {_cell(', '.join(e['categories']))} | "
                  f"{_cell(e['message'])} |" for e in events]
    else:
        lines.append("No events were read." if not states[2:3] or not states[2].get("done_at")
                     else "AWS reported no events for the temporary resources.")
    return "\n".join(lines) + "\n"


def _csv(cr: dict, states: list[dict]) -> str:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["section", "name", "status", "started_at", "ended_at", "detail"])
    for key, value in _summary(cr, states):
        w.writerow(["summary", key, "", "", "", value])
    for r in _step_rows(states):
        w.writerow(["step", r["step"], r["status"], r["started_at"] or "", r["ended_at"] or "", r["detail"] or ""])
    for e in _events(states):
        w.writerow(["event", e["source"], ", ".join(e["categories"]), e["date"], "", e["message"]])
    return out.getvalue()


def build(cr: dict, states: list[dict]) -> dict[str, str]:
    return {"md": _md(cr, states), "csv": _csv(cr, states)}


def add_retry(files: dict[str, str], at: str, cleanup: str, detail: str | None) -> dict[str, str]:
    """The report with a cleanup retry appended (the original findings are kept as they were)."""
    label = CLEANUP_LABEL.get(cleanup, cleanup)
    out = dict(files)
    if "md" in out:
        out["md"] = out["md"].rstrip("\n") + (f"\n\n## Cleanup retried\n\n- **at:** {at}\n- **cleanup:** {label}\n"
                                               + (f"- **detail:** {_cell(detail)}\n" if detail else ""))
    if "csv" in out:
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerow(["cleanup_retry", "cleaned_up", label, at, at, detail or ""])
        out["csv"] = out["csv"] + buf.getvalue()
    return out
