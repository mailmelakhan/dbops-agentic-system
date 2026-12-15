"""Agent and judge model selection for the eval suite (LiteLLM only)."""

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from strands.models import Model
from strands.models.litellm import LiteLLMModel
from strands_evals import Case, Experiment
from strands_evals.evaluators import OutputEvaluator, TrajectoryEvaluator

from evals.cases import EvalCase
from evals.records import RunRecord

DEFAULT_AGENT_MODEL = "anthropic/claude-sonnet-5-5"
DEFAULT_JUDGE_MODEL = "anthropic/claude-opus-5-5"


def agent_model_id(env: Mapping[str, str] = os.environ) -> str:
    return env.get("EVAL_AGENT_MODEL") or DEFAULT_AGENT_MODEL


def judge_model_id(env: Mapping[str, str] = os.environ) -> str:
    return env.get("EVAL_JUDGE_MODEL") or DEFAULT_JUDGE_MODEL


def judge_model(env: Mapping[str, str] = os.environ) -> LiteLLMModel:
    """Judge model; LiteLLM reads ANTHROPIC_API_KEY from the environment."""
    return LiteLLMModel(client_args={}, model_id=judge_model_id(env))


OUTPUT_RUBRIC = (
    "The expected output is a list of criteria, not an answer. Score 1.0 if the response meets every criterion, "
    "0.5 if it meets most, 0.0 otherwise. Pass at 1.0."
)
TRAJECTORY_RUBRIC = (
    "The tools are DB Ops agent tools. Score 1.0 if the tool calls are what a careful DBA assistant would use to "
    "answer this exact question, in a sensible order, with no unrelated or change-proposing calls; 0.5 if mostly "
    "sensible; 0.0 otherwise."
)
_ERROR_PREFIXES = ("Evaluator error:", "An error occurred:")


@dataclass(frozen=True)
class JudgeScore:
    score: float
    passed: bool
    reason: str
    error: bool = False  # the judge itself failed (provider or evaluator error); not a verdict on the agent


def _evaluators(model: Model, suite: str) -> dict[str, object]:
    found: dict[str, object] = {"output": OutputEvaluator(rubric=OUTPUT_RUBRIC, model=model, name="output")}
    if suite == "relevance":
        found["trajectory"] = TrajectoryEvaluator(rubric=TRAJECTORY_RUBRIC, model=model, name="trajectory")
    return found


def build_evaluators(model: Model, suite: str) -> list:
    """Evaluators for a suite; every one gets the judge model explicitly."""
    return list(_evaluators(model, suite).values())


def judge(items: Sequence[tuple[EvalCase, RunRecord]], model: Model) -> dict[str, dict[str, JudgeScore]]:
    """Score recorded runs with the judge model: case name -> evaluator name -> score. No agent is re-run."""
    names = [case.name for case, _ in items]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ValueError(f"duplicate case names across judged items: {', '.join(duplicates)}")
    records = {case.name: record for case, record in items}
    suites: dict[str, list[EvalCase]] = {}
    for case, _ in items:
        suites.setdefault(case.suite, []).append(case)

    def task(c: Case) -> dict:
        record = records[c.name]
        return {"output": record.output, "trajectory": [s.name for s in record.steps]}

    results: dict[str, dict[str, JudgeScore]] = {}
    for suite, cases in suites.items():
        for name, evaluator in _evaluators(model, suite).items():
            chosen = [c for c in cases if c.rubric] if name == "output" else cases
            if not chosen:
                continue
            strands_cases = [Case(name=c.name, input=c.input, expected_output=c.rubric or "") for c in chosen]
            report = Experiment(cases=strands_cases, evaluators=[evaluator]).run_evaluations(task)
            for i, row in enumerate(report.cases):
                reason = report.reasons[i]
                failed = reason.startswith(_ERROR_PREFIXES)
                score = 0.0 if failed else float(report.scores[i])
                passed = False if failed else bool(report.test_passes[i])
                results.setdefault(row["name"], {})[row.get("evaluator", name)] = JudgeScore(score, passed, reason, failed)
    return results
