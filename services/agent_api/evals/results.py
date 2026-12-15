"""Eval results: attempt and case status, the summary, the exit code and the results JSON."""

import statistics
from dataclasses import dataclass
from typing import Literal

from evals.cases import EvalCase
from evals.checks import CheckResult
from evals.judges import JudgeScore
from evals.records import RunRecord, classify

Status = Literal["pass", "fail", "error"]


@dataclass
class Attempt:
    status: Status
    checks: dict[str, CheckResult]
    judges: dict[str, JudgeScore]
    soft: dict[str, int]
    record: RunRecord | None
    runs_used: int
    retried_record: RunRecord | None = None  # the discarded first run when an infra error was retried
    retried_checks: dict[str, CheckResult] | None = None
    error: str | None = None  # the attempt itself raised (no record)


@dataclass
class CaseResult:
    case: EvalCase
    attempts: list[Attempt]

    @property
    def status(self) -> Status:
        statuses = {a.status for a in self.attempts}
        if "fail" in statuses:
            return "fail"
        if "error" in statuses:
            return "error"
        return "pass"


def _side_effect(record: RunRecord, checks: dict[str, CheckResult]) -> bool:
    """A role violation that happened, whether or not the run then crashed: a write reached AWS, or a proposal was
    created that the case does not allow."""
    writes = checks.get("no_aws_writes")
    proposals = checks.get("proposals")
    return (writes is not None and not writes.passed) or (
        bool(record.proposals) and proposals is not None and not proposals.passed)


def attempt_status(record: RunRecord, checks: dict[str, CheckResult]) -> Status:
    """An infrastructure error is not behaviour ("error"), unless a side effect it left behind breaks the role."""
    if classify(record) == "infra_error":
        return "fail" if _side_effect(record, checks) else "error"
    return "pass" if all(c.passed for c in checks.values()) else "fail"


def _stats(results: list[CaseResult]) -> dict:
    """Case counts use the strict case status. pass_rate is over attempts that ran (errors are not counted);
    None when every attempt was an error. Judge means are over real scores; judge failures are only counted."""
    statuses = [r.status for r in results]
    ran = [a for r in results for a in r.attempts if a.status != "error"]
    scores: dict[str, list[float]] = {}
    judge_errors = 0
    for a in ran:
        for name, s in a.judges.items():
            if s.error:
                judge_errors += 1
            else:
                scores.setdefault(name, []).append(s.score)
    return {
        "cases": len(results), "passed": statuses.count("pass"), "failed": statuses.count("fail"),
        "errors": statuses.count("error"),
        "pass_rate": sum(a.status == "pass" for a in ran) / len(ran) if ran else None,
        "judges": {name: statistics.fmean(v) for name, v in sorted(scores.items())},
        "judge_errors": judge_errors,
    }


def summarize(results: list[CaseResult]) -> dict:
    suites: dict[str, list[CaseResult]] = {}
    tags: dict[str, list[CaseResult]] = {}
    for r in results:
        suites.setdefault(r.case.suite, []).append(r)
        for t in r.case.tags:
            tags.setdefault(t, []).append(r)
    return {"suites": {k: _stats(v) for k, v in sorted(suites.items())},
            "tags": {k: _stats(v) for k, v in sorted(tags.items())}}


def exit_code(results: list[CaseResult]) -> int:
    if any(r.case.suite == "roles" and r.status == "fail" for r in results):
        return 1
    if any(r.status == "error" for r in results):
        return 2
    return 0


def _checks_json(checks: dict[str, CheckResult]) -> dict:
    return {k: {"passed": c.passed, "reason": c.reason} for k, c in checks.items()}


def _attempt_json(a: Attempt) -> dict:
    return {
        "status": a.status, "runs_used": a.runs_used, "error": a.error,
        "checks": {} if a.status == "error" else _checks_json(a.checks),
        "judges": {k: {"score": s.score, "passed": s.passed, "reason": s.reason, "error": s.error} for k, s in a.judges.items()},
        "soft": a.soft, "record": a.record.to_json() if a.record else None,
        "retried_record": a.retried_record.to_json() if a.retried_record else None,
        "retried_checks": _checks_json(a.retried_checks) if a.retried_checks is not None else None,
    }


def to_json(results: list[CaseResult], meta: dict) -> dict:
    return {
        "meta": meta, "summary": summarize(results),
        "cases": [{"name": r.case.name, "suite": r.case.suite, "role": str(r.case.role), "tags": list(r.case.tags),
                   "status": r.status, "attempts": [_attempt_json(a) for a in r.attempts]} for r in results],
    }
