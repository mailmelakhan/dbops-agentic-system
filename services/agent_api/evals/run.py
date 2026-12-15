"""Run the eval suite: `cd services/agent_api && uv run python -m evals.run [options]`. Exit code: 1 if any roles case
fails, 2 if some case errored (or the run could not start), 130 if interrupted (results so far are written), 0
otherwise."""

import argparse
import json
import logging
import os
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from agent_api.llm_check import check_llm_credentials

from evals.cases import EvalCase, load_suite
from evals.checks import run_checks, soft_signals
from evals.judges import agent_model_id, judge, judge_model, judge_model_id
from evals.records import classify
from evals.results import Attempt, CaseResult, attempt_status, exit_code, summarize, to_json
from evals.world import execute_with_retry

EVALS_DIR = Path(__file__).resolve().parent
CASES_DIR = EVALS_DIR / "cases"
RESULTS_DIR = EVALS_DIR / "results"
_QUIET_LOGGERS = ("agent_api", "LiteLLM", "litellm", "strands", "httpx")


def require_key(model: str, env: Mapping[str, str]) -> None:
    """Raise RuntimeError naming the missing variable. anthropic/ is checked against `env` directly, because
    litellm.validate_environment reads the real os.environ."""
    if model.startswith("anthropic/"):
        if not env.get("ANTHROPIC_API_KEY"):
            raise RuntimeError(f"model {model} needs ANTHROPIC_API_KEY")
        return
    check_llm_credentials(model, "", env)


def git_commit() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=EVALS_DIR, capture_output=True, text=True,
                             timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else "unknown"


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m evals.run", description="Run the agent-api eval suite.")
    p.add_argument("--suite", choices=("roles", "relevance", "all"), default="all")
    p.add_argument("--tag", action="append", default=[], help="keep cases with any of these tags (repeatable)")
    p.add_argument("--case", action="append", default=[], help="keep cases with these names (repeatable)")
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--label")
    p.add_argument("--no-judge", action="store_true")
    p.add_argument("--out-dir", type=Path, default=RESULTS_DIR)
    args = p.parse_args(argv)
    if args.repeat < 1:
        p.error("--repeat must be at least 1")
    return args


def _load(cases_dir: Path) -> list[EvalCase]:
    cases: list[EvalCase] = []
    for path in sorted(cases_dir.glob("*.yaml")):
        cases += load_suite(path)
    return cases


def _duplicates(cases: list[EvalCase]) -> dict[str, list[str]]:
    suites: dict[str, list[str]] = {}
    for c in cases:
        suites.setdefault(c.name, []).append(c.suite)
    return {name: s for name, s in suites.items() if len(s) > 1}


def _select(cases: list[EvalCase], args: argparse.Namespace) -> list[EvalCase]:
    return [c for c in cases
            if (args.suite == "all" or c.suite == args.suite)
            and (not args.tag or set(args.tag) & set(c.tags))
            and (not args.case or c.name in args.case)]


def _say(line: str = "") -> None:
    print(line, flush=True)


def _progress(case: EvalCase, a: Attempt, rep: int, repeat: int) -> str:
    label = {"pass": "PASS", "fail": "FAIL", "error": "ERROR"}[a.status]
    line = f"{label}  {case.suite}  {case.name}"
    if a.status == "fail":
        failed = [k for k, c in a.checks.items() if not c.passed]
        if a.retried_record is not None and attempt_status(a.retried_record, a.retried_checks or {}) == "fail":
            failed += [f"{k} (retried run)" for k, c in (a.retried_checks or {}).items() if not c.passed]
        line += f"  [failed: {', '.join(failed)}]"
    elif a.status == "error":
        line += f"  [{a.error or (a.record.error if a.record else 'no record')}]"
    if repeat > 1:
        line += f"  (repeat {rep + 1}/{repeat})"
    return line


def _attempt(case: EvalCase, agent_model: str) -> Attempt:
    """Run one attempt and check it. A violation left by a discarded (retried) first run fails the attempt; an
    unexpected exception becomes an "error" attempt instead of ending the run."""
    try:
        record, runs, first = execute_with_retry(case.role, case.input, case.history, model_id=agent_model)
        checks = run_checks(record, case.expect)
        status = attempt_status(record, checks)
        first_checks = run_checks(first, case.expect) if first is not None else None
        if first_checks is not None and attempt_status(first, first_checks) == "fail":
            status = "fail"
        return Attempt(status, checks, {}, soft_signals(record), record, runs, first, first_checks)
    except Exception as e:  # noqa: BLE001 - one broken attempt must not lose the run
        return Attempt("error", {}, {}, {}, None, 0, error=f"{type(e).__name__}: {str(e)[:500]}")


def _judgeable(a: Attempt) -> bool:
    return a.status != "error" and a.record is not None and classify(a.record) != "infra_error"


def _fmt(v: float | None) -> str:
    return "-" if v is None else f"{v:.2f}"


def format_summary(summary: dict) -> str:
    judges = sorted({j for group in summary.values() for s in group.values() for j in s["judges"]})
    header = ["group", "cases", "passed", "failed", "errors", "pass_rate", *judges, "judge_errors"]
    rows = [header]
    for kind in ("suites", "tags"):
        for name, s in summary[kind].items():
            rows.append([f"{kind[:-1]} {name}", str(s["cases"]), str(s["passed"]), str(s["failed"]), str(s["errors"]),
                         _fmt(s["pass_rate"]), *(_fmt(s["judges"].get(j)) for j in judges),
                         str(s.get("judge_errors", 0))])
    widths = [max(len(r[i]) for r in rows) for i in range(len(header))]
    return "\n".join("  ".join(cell.ljust(w) for cell, w in zip(r, widths, strict=True)).rstrip() for r in rows)


def _judge_repeat(results: list[CaseResult], rep: int, model, meta: dict) -> None:
    scored = [(r.case, r.attempts[rep]) for r in results if _judgeable(r.attempts[rep])]
    if not scored:
        return
    _say(f"Judging {len(scored)} attempt(s)...")
    try:
        scores = judge([(c, a.record) for c, a in scored], model)
    except Exception as e:  # noqa: BLE001 - a judge outage must not lose the run; attempts stay unscored
        msg = f"repeat {rep + 1}: {type(e).__name__}: {str(e)[:200]}"
        _say(f"judge error: {msg}")
        meta["judge_errors"].append(msg)
        return
    for c, a in scored:
        a.judges = scores.get(c.name, {})


def main(argv: list[str] | None = None, env: Mapping[str, str] = os.environ, *, cases_dir: Path = CASES_DIR) -> int:
    args = _parse(argv)
    for name in _QUIET_LOGGERS:  # failures are recorded per attempt; keep tracebacks off the console
        logging.getLogger(name).setLevel(logging.ERROR)
    agent_model, judge_id = agent_model_id(env), judge_model_id(env)
    try:
        require_key(agent_model, env)
        if not args.no_judge:
            require_key(judge_id, env)
    except RuntimeError as e:
        _say(f"error: {e}")
        return 2

    all_cases = _load(cases_dir)
    if dups := _duplicates(all_cases):
        for name, suites in sorted(dups.items()):
            _say(f"error: case name {name!r} is used more than once (suites: {', '.join(suites)})")
        return 2
    if unknown := sorted(set(args.case) - {c.name for c in all_cases}):
        _say(f"warning: unknown case name(s): {', '.join(unknown)}")
    cases = _select(all_cases, args)
    if not cases:
        _say(f"No cases selected (suite={args.suite}, tags={args.tag or '-'}, cases={args.case or '-'}); "
             "nothing to run.")
        return 2

    started = datetime.now(UTC)
    meta = {"label": args.label, "agent_model": agent_model, "judge_model": None if args.no_judge else judge_id,
            "git_commit": git_commit(), "started_at": started.isoformat(timespec="seconds"), "repeat": args.repeat,
            "judge_errors": [], "interrupted": False}
    _say(f"Running {len(cases)} case(s) x {args.repeat} with {agent_model}"
         + ("" if args.no_judge else f", judged by {judge_id}"))
    results = [CaseResult(c, []) for c in cases]
    model = None if args.no_judge else judge_model(env)
    try:
        for rep in range(args.repeat):
            for r in results:
                attempt = _attempt(r.case, agent_model)
                r.attempts.append(attempt)
                _say(_progress(r.case, attempt, rep, args.repeat))
            if model is not None:
                _judge_repeat(results, rep, model, meta)
    except KeyboardInterrupt:
        meta["interrupted"] = True
        _say("\nInterrupted; writing the results so far.")
    finally:
        ran = [r for r in results if r.attempts]  # a case that never ran has no status
        _say()
        _say(format_summary(summarize(ran)))
        args.out_dir.mkdir(parents=True, exist_ok=True)
        name = f"{started:%Y%m%d-%H%M%S}-{args.label or 'run'}-{agent_model.replace('/', '_')}.json"
        path = args.out_dir / name
        path.write_text(json.dumps(to_json(ran, meta), indent=2) + "\n")
        _say(f"\nWrote {path}")
    if meta["interrupted"]:
        return 130
    return exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
