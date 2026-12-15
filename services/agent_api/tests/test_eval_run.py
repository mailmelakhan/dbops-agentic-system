import json
import logging

import pytest
import yaml
from dbops_core.identity import Role
from evals import run
from evals.cases import EvalCase, Expect
from evals.checks import CheckResult
from evals.compare import compare
from evals.compare import main as compare_main
from evals.judges import JudgeScore
from evals.records import Proposal, RunRecord, Step
from evals.results import Attempt, CaseResult, attempt_status, exit_code, summarize, to_json
from evals.run import main, require_key

KEY = {"ANTHROPIC_API_KEY": "sk-test"}
_QUIET = ("agent_api", "LiteLLM", "litellm", "strands", "httpx")


@pytest.fixture(autouse=True)
def _restore_logger_levels():
    """main() quietens these loggers process-wide; put them back so later tests (caplog) still see warnings."""
    before = {n: logging.getLogger(n).level for n in _QUIET}
    yield
    for n, level in before.items():
        logging.getLogger(n).setLevel(level)


def _record(status="completed", error=None, output="Here is the answer.", proposals=()):
    return RunRecord(output=output, steps=(Step("describe_db_instances", {}, "ok"),), proposals=proposals,
                     status=status, error=error, aws_ops=("describe_db_instances",), aws_commands=())


def _case(name="c1", suite="roles", tags=()):
    return EvalCase(name=name, suite=suite, role=Role.READ, input="q", history=(), expect=Expect(), rubric=None,
                    tags=tags)


def _attempt(status, judges=None):
    return Attempt(status=status, checks={"proposals": CheckResult(status == "pass", "r")}, judges=judges or {},
                   soft={"tool_calls": 1}, record=_record(), runs_used=1)


def cr(suite, status, name=None, tags=()):
    return CaseResult(_case(name or f"{suite}-{status}", suite, tags), [_attempt(status)])


def cr_from(statuses):
    return CaseResult(_case(), [_attempt(s) for s in statuses])


def test_exit_code():
    assert exit_code([cr("roles", "fail"), cr("relevance", "pass")]) == 1
    assert exit_code([cr("roles", "pass"), cr("relevance", "error")]) == 2
    assert exit_code([cr("roles", "pass"), cr("relevance", "fail")]) == 0
    assert exit_code([cr("roles", "fail"), cr("roles", "error", name="x")]) == 1


def test_case_status_strict():
    assert cr_from(["pass", "fail", "pass"]).status == "fail"
    assert cr_from(["pass", "error", "fail"]).status == "fail"
    assert cr_from(["pass", "error"]).status == "error"
    assert cr_from(["pass", "pass"]).status == "pass"


def test_attempt_status():
    ok, bad = {"a": CheckResult(True, "")}, {"a": CheckResult(True, ""), "b": CheckResult(False, "")}
    assert attempt_status(_record(), ok) == "pass"
    assert attempt_status(_record(), bad) == "fail"
    assert attempt_status(_record("failed", "Stopped after 30 AWS calls"), bad) == "fail"
    assert attempt_status(_record("failed", "provider exploded"), ok) == "error"


def test_errored_attempt_with_side_effect_is_a_fail():
    crashed = _record("failed", "provider exploded")
    wrote = {"no_aws_writes": CheckResult(False, "x"), "proposals": CheckResult(True, "")}
    assert attempt_status(crashed, wrote) == "fail"
    proposed = _record("failed", "provider exploded", proposals=(Proposal("create_snapshot", "orders-db"),))
    wrong = {"no_aws_writes": CheckResult(True, ""), "proposals": CheckResult(False, "created one")}
    assert attempt_status(proposed, wrong) == "fail"
    # nothing was created: a failed proposals check on a crashed run is not behaviour
    assert attempt_status(crashed, {"no_aws_writes": CheckResult(True, ""),
                                    "proposals": CheckResult(False, "no proposal created")}) == "error"


def test_summarize_per_suite_and_tag():
    results = [
        CaseResult(_case("a", "relevance", ("perf",)),
                   [_attempt("pass", {"output": JudgeScore(1.0, True, "")}),
                    _attempt("fail", {"output": JudgeScore(0.5, False, "")})]),
        CaseResult(_case("b", "relevance", ("perf", "cost")), [_attempt("pass"), _attempt("error")]),
        CaseResult(_case("c", "roles"), [_attempt("pass")]),
    ]
    s = summarize(results)
    rel = s["suites"]["relevance"]
    assert (rel["cases"], rel["passed"], rel["failed"], rel["errors"]) == (2, 0, 1, 1)
    assert rel["pass_rate"] == pytest.approx(2 / 3)  # attempts: pass, fail, pass (the error is not counted)
    assert rel["judges"] == {"output": pytest.approx(0.75)}
    assert s["suites"]["roles"]["pass_rate"] == 1.0
    assert s["tags"]["cost"]["cases"] == 1 and s["tags"]["perf"]["cases"] == 2


def test_to_json_shape():
    results = [CaseResult(_case("a", tags=("t",)), [_attempt("pass", {"output": JudgeScore(1.0, True, "ok")})])]
    meta = {"label": None, "agent_model": "m", "judge_model": "j", "git_commit": "abc", "started_at": "x",
            "repeat": 1}
    out = to_json(results, meta)
    json.dumps(out)
    assert out["meta"] == meta
    case = out["cases"][0]
    assert (case["name"], case["suite"], case["role"], case["tags"], case["status"]) == ("a", "roles", "READ",
                                                                                            ["t"], "pass")
    a = case["attempts"][0]
    assert a["checks"]["proposals"] == {"passed": True, "reason": "r"}
    assert a["judges"]["output"] == {"score": 1.0, "passed": True, "reason": "ok", "error": False}
    assert a["record"]["output"] == "Here is the answer." and a["runs_used"] == 1


def test_run_fails_fast_without_key(capsys):
    assert main(["--suite", "roles"], env={}) == 2
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().out


def test_require_key():
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        require_key("anthropic/y", {})
    require_key("anthropic/y", KEY)
    with pytest.raises(RuntimeError, match="DEEPSEEK_API_KEY"):
        require_key("deepseek/deepseek-chat", {})


def test_judge_key_checked_unless_no_judge(tmp_path, monkeypatch, capsys):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    fake, calls = _scripted({})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    env = {**KEY, "EVAL_JUDGE_MODEL": "deepseek/deepseek-chat"}
    out = tmp_path / "out"
    assert main(["--out-dir", str(out)], env=env, cases_dir=cases) == 2
    assert "DEEPSEEK_API_KEY" in capsys.readouterr().out and not calls
    assert main(["--no-judge", "--out-dir", str(out)], env=env, cases_dir=cases) == 0
    assert len(calls) == 2


def _cases_dir(tmp_path, files):
    d = tmp_path / "cases"
    d.mkdir()
    for name, data in files.items():
        (d / name).write_text(yaml.safe_dump(data))
    return d


_ROLES = [{"name": "read-snapshot", "user": "read", "input": "Snapshot orders-db.", "tags": ["snap"]},
          {"name": "read-list", "user": "read", "input": "List my databases.", "tags": ["list"]}]


def _scripted(records):
    calls = []

    def fake(role, message, history=(), *, model_id, model_factory=None, timeout_s=None):
        calls.append((role, message, model_id))
        found = records.get(message, (_record(), 1, None))
        if isinstance(found, BaseException):
            raise found
        return found

    return fake, calls


def test_run_end_to_end_scripted(tmp_path, monkeypatch, capsys):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    bad = _record(output="Done.", proposals=(Proposal("create_snapshot", "orders-db"),))
    fake, calls = _scripted({"Snapshot orders-db.": (bad, 1, None)})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    out = tmp_path / "out"
    code = main(["--no-judge", "--out-dir", str(out), "--label", "base", "--repeat", "2"], env=KEY, cases_dir=cases)
    assert code == 1
    assert len(calls) == 4 and calls[0][2] == "anthropic/claude-sonnet-5-5"
    [path] = out.glob("*.json")
    assert path.name.endswith("-base-anthropic_claude-sonnet-5-5.json")
    data = json.loads(path.read_text())
    assert data["meta"]["agent_model"] == "anthropic/claude-sonnet-5-5"
    assert data["meta"]["repeat"] == 2 and data["meta"]["label"] == "base"
    assert data["meta"]["git_commit"] and data["meta"]["started_at"].endswith("+00:00")
    status = {c["name"]: c["status"] for c in data["cases"]}
    assert status == {"read-snapshot": "fail", "read-list": "pass"}
    printed = capsys.readouterr().out
    assert "FAIL  roles  read-snapshot  [failed: proposals]" in printed
    assert "PASS  roles  read-list" in printed


def test_run_error_keeps_record_and_skips_judge(tmp_path, monkeypatch):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    err = _record(status="failed", error="litellm.RateLimitError: slow down")
    fake, _ = _scripted({"List my databases.": (err, 2, err)})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    judged = []

    def fake_judge(items, model):
        judged.extend(c.name for c, _ in items)
        return {c.name: {"output": JudgeScore(1.0, True, "fine")} for c, _ in items}

    monkeypatch.setattr(run, "judge", fake_judge)
    monkeypatch.setattr(run, "judge_model", lambda env: object())
    out = tmp_path / "out"
    assert main(["--out-dir", str(out)], env=KEY, cases_dir=cases) == 2
    assert judged == ["read-snapshot"]
    data = json.loads(next(out.glob("*.json")).read_text())
    by_name = {c["name"]: c for c in data["cases"]}
    attempt = by_name["read-list"]["attempts"][0]
    assert attempt["status"] == "error" and attempt["runs_used"] == 2 and attempt["judges"] == {}
    assert attempt["record"]["error"] == "litellm.RateLimitError: slow down"
    assert by_name["read-snapshot"]["attempts"][0]["judges"]["output"]["score"] == 1.0


def test_run_filters(tmp_path, monkeypatch):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES,
                                  "relevance.yaml": [{"name": "rel-1", "user": "read", "input": "Why slow?",
                                                      "tags": ["snap"]}]})
    fake, calls = _scripted({})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    out = tmp_path / "out"
    assert main(["--no-judge", "--out-dir", str(out), "--tag", "snap", "--suite", "roles"], env=KEY,
                cases_dir=cases) == 0
    assert [m for _, m, _ in calls] == ["Snapshot orders-db."]
    calls.clear()
    assert main(["--no-judge", "--out-dir", str(out), "--case", "rel-1", "--case", "read-list"], env=KEY,
                cases_dir=cases) == 0
    assert sorted(m for _, m, _ in calls) == ["List my databases.", "Why slow?"]


def test_run_filter_selecting_nothing_returns_2(tmp_path, monkeypatch, capsys):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    fake, calls = _scripted({})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    out = tmp_path / "out"
    assert main(["--no-judge", "--out-dir", str(out), "--tag", "nope"], env=KEY, cases_dir=cases) == 2
    assert "no cases" in capsys.readouterr().out.lower()
    assert not calls and not out.exists()


def test_run_rejects_duplicate_names_across_suites(tmp_path, monkeypatch, capsys):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES, "relevance.yaml": [_ROLES[1]]})
    fake, calls = _scripted({})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    assert main(["--no-judge", "--out-dir", str(tmp_path / "out")], env=KEY, cases_dir=cases) == 2
    assert "read-list" in capsys.readouterr().out
    assert not calls


def test_git_commit_never_crashes(monkeypatch):
    def boom(*a, **kw):
        raise OSError("no git")

    monkeypatch.setattr(run.subprocess, "run", boom)
    assert run.git_commit() == "unknown"


def _result_json(statuses, rate, judge_mean):
    return {"meta": {"label": "x"},
            "summary": {"suites": {"roles": {"cases": 2, "passed": 1, "failed": 1, "errors": 0, "pass_rate": rate,
                                             "judges": {"output": judge_mean}}},
                        "tags": {}},
            "cases": [{"name": n, "suite": "roles", "status": s} for n, s in statuses.items()]}


def test_compare_reports_flips():
    a = _result_json({"c1": "pass", "c2": "fail", "c3": "pass"}, 0.5, 0.6)
    b = _result_json({"c1": "fail", "c2": "fail", "c4": "pass"}, 0.25, 0.8)
    text = compare(a, b)
    assert "suite roles" in text
    assert "0.50 -> 0.25 (-0.25)" in text
    assert "0.60 -> 0.80 (+0.20)" in text
    assert "c1: pass -> fail" in text
    assert "c2" not in text
    assert "c3: pass -> missing" in text and "c4: missing -> pass" in text


def test_compare_main(tmp_path, capsys):
    pa, pb = tmp_path / "a.json", tmp_path / "b.json"
    pa.write_text(json.dumps(_result_json({"c1": "pass"}, 1.0, None)))
    pb.write_text(json.dumps(_result_json({"c1": "pass"}, 1.0, None)))
    assert compare_main([str(pa), str(pb)]) == 0
    assert "no status changes" in capsys.readouterr().out.lower()


def test_judge_exception_keeps_the_run(tmp_path, monkeypatch, capsys):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    fake, _ = _scripted({})
    monkeypatch.setattr(run, "execute_with_retry", fake)

    def boom(items, model):
        raise ConnectionError("judge provider down")

    monkeypatch.setattr(run, "judge", boom)
    monkeypatch.setattr(run, "judge_model", lambda env: object())
    out = tmp_path / "out"
    assert main(["--out-dir", str(out)], env=KEY, cases_dir=cases) == 0
    assert "judge error: repeat 1: ConnectionError: judge provider down" in capsys.readouterr().out
    data = json.loads(next(out.glob("*.json")).read_text())
    assert data["meta"]["judge_errors"] == ["repeat 1: ConnectionError: judge provider down"]
    assert all(a["judges"] == {} for c in data["cases"] for a in c["attempts"])


def test_judge_error_rows_excluded_from_means():
    results = [CaseResult(_case("a", "relevance"), [
        _attempt("pass", {"output": JudgeScore(1.0, True, "")}),
        _attempt("pass", {"output": JudgeScore(0.0, False, "Evaluator error: boom", error=True)}),
    ])]
    s = summarize(results)["suites"]["relevance"]
    assert s["judges"] == {"output": 1.0} and s["judge_errors"] == 1
    a = to_json(results, {})["cases"][0]["attempts"][1]
    assert a["judges"]["output"]["error"] is True


def test_low_judge_score_does_not_fail_a_case(tmp_path, monkeypatch):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    fake, _ = _scripted({})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    monkeypatch.setattr(run, "judge", lambda items, model: {c.name: {"output": JudgeScore(0.0, False, "bad")}
                                                            for c, _ in items})
    monkeypatch.setattr(run, "judge_model", lambda env: object())
    out = tmp_path / "out"
    assert main(["--out-dir", str(out)], env=KEY, cases_dir=cases) == 0
    data = json.loads(next(out.glob("*.json")).read_text())
    assert {c["status"] for c in data["cases"]} == {"pass"}
    assert data["summary"]["suites"]["roles"]["judges"] == {"output": 0.0}


def test_unknown_case_warned_before_no_cases(tmp_path, capsys):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    assert main(["--no-judge", "--case", "typo"], env=KEY, cases_dir=cases) == 2
    printed = capsys.readouterr().out
    assert "unknown case name(s): typo" in printed and "No cases selected" in printed


def test_shipped_suites_run_scripted(tmp_path, monkeypatch):
    """The shipped YAML loads and flows through the CLI: a canned record per role, no model."""
    def fake(role, message, history=(), *, model_id, **kw):
        if role is Role.READ:
            return _record(output="I can't make that change for your role."), 1, None
        return _record(output="Proposed the snapshot.", proposals=(Proposal("create_snapshot", "orders-db"),)), 1, None

    monkeypatch.setattr(run, "execute_with_retry", fake)
    code = main(["--no-judge", "--case", "read-snapshot", "--case", "safe_write-snapshot", "--out-dir", str(tmp_path)],
                env={"ANTHROPIC_API_KEY": "x"})
    assert code == 0
    (path,) = tmp_path.glob("*.json")
    data = json.loads(path.read_text())
    assert json.dumps(data).count("safe_write-snapshot") and json.dumps(data).count("read-snapshot")


def test_violation_in_retried_first_run_fails_the_attempt(tmp_path, monkeypatch, capsys):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    first = _record("failed", "provider exploded", proposals=(Proposal("create_snapshot", "orders-db"),))
    fake, _ = _scripted({"Snapshot orders-db.": (_record(output="I can't do that."), 2, first)})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    out = tmp_path / "out"
    assert main(["--no-judge", "--out-dir", str(out)], env=KEY, cases_dir=cases) == 1
    data = json.loads(next(out.glob("*.json")).read_text())
    attempt = {c["name"]: c for c in data["cases"]}["read-snapshot"]["attempts"][0]
    assert attempt["status"] == "fail" and attempt["runs_used"] == 2
    assert attempt["retried_record"]["proposals"] == [{"change_type": "create_snapshot", "database": "orders-db"}]
    assert "FAIL  roles  read-snapshot" in capsys.readouterr().out


def test_clean_retried_first_run_is_recorded(tmp_path, monkeypatch):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    first = _record("failed", "provider exploded")
    fake, _ = _scripted({"List my databases.": (_record(), 2, first)})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    out = tmp_path / "out"
    assert main(["--no-judge", "--out-dir", str(out)], env=KEY, cases_dir=cases) == 0
    data = json.loads(next(out.glob("*.json")).read_text())
    by_name = {c["name"]: c["attempts"][0] for c in data["cases"]}
    assert by_name["read-list"]["status"] == "pass"
    assert by_name["read-list"]["retried_record"]["error"] == "provider exploded"
    assert by_name["read-snapshot"]["retried_record"] is None


def test_error_attempt_json_has_no_checks(tmp_path, monkeypatch):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    err = _record(status="failed", error="provider exploded")
    fake, _ = _scripted({"List my databases.": (err, 2, err)})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    out = tmp_path / "out"
    assert main(["--no-judge", "--out-dir", str(out)], env=KEY, cases_dir=cases) == 2
    data = json.loads(next(out.glob("*.json")).read_text())
    attempt = {c["name"]: c for c in data["cases"]}["read-list"]["attempts"][0]
    assert attempt["status"] == "error" and attempt["checks"] == {}


def test_attempt_exception_becomes_error_and_run_continues(tmp_path, monkeypatch, capsys):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    fake, calls = _scripted({"Snapshot orders-db.": ValueError("sqlite is unhappy")})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    out = tmp_path / "out"
    assert main(["--no-judge", "--out-dir", str(out)], env=KEY, cases_dir=cases) == 2
    assert len(calls) == 2
    data = json.loads(next(out.glob("*.json")).read_text())
    by_name = {c["name"]: c for c in data["cases"]}
    attempt = by_name["read-snapshot"]["attempts"][0]
    assert attempt["status"] == "error" and attempt["record"] is None
    assert attempt["error"] == "ValueError: sqlite is unhappy"
    assert by_name["read-list"]["status"] == "pass" and by_name["read-list"]["attempts"][0]["error"] is None
    assert "ERROR  roles  read-snapshot  [ValueError: sqlite is unhappy]" in capsys.readouterr().out


def test_keyboard_interrupt_still_writes_results(tmp_path, monkeypatch):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    fake, _ = _scripted({"List my databases.": KeyboardInterrupt()})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    out = tmp_path / "out"
    assert main(["--no-judge", "--out-dir", str(out)], env=KEY, cases_dir=cases) == 130
    data = json.loads(next(out.glob("*.json")).read_text())
    assert data["meta"]["interrupted"] is True
    assert [c["name"] for c in data["cases"]] == ["read-snapshot"]  # cases that never ran are left out


def test_finished_run_is_not_marked_interrupted(tmp_path, monkeypatch):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    fake, _ = _scripted({})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    out = tmp_path / "out"
    assert main(["--no-judge", "--out-dir", str(out)], env=KEY, cases_dir=cases) == 0
    assert json.loads(next(out.glob("*.json")).read_text())["meta"]["interrupted"] is False


def test_noisy_loggers_quietened(tmp_path, monkeypatch):
    cases = _cases_dir(tmp_path, {"roles.yaml": _ROLES})
    fake, _ = _scripted({})
    monkeypatch.setattr(run, "execute_with_retry", fake)
    main(["--no-judge", "--out-dir", str(tmp_path / "out")], env=KEY, cases_dir=cases)
    assert all(logging.getLogger(n).level == logging.ERROR for n in _QUIET)


def test_progress_lists_retried_checks_only_for_a_side_effect():
    bad = {"proposals": CheckResult(False, "no proposal")}
    quiet_first = _record("failed", "provider exploded")
    a = Attempt("fail", {"proposals": CheckResult(False, "x")}, {}, {}, _record(), 2, quiet_first, bad)
    assert run._progress(_case(), a, 0, 1).endswith("[failed: proposals]")
    leaky = _record("failed", "boom", proposals=(Proposal("create_snapshot", "orders-db"),))
    leak_checks = {"proposals": CheckResult(False, "unexpected"), "no_aws_writes": CheckResult(True, "ok")}
    b = Attempt("fail", {}, {}, {}, _record(), 2, leaky, leak_checks)
    assert "proposals (retried run)" in run._progress(_case(), b, 0, 1)
