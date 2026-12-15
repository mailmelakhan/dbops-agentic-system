import json

import pytest
from dbops_core.identity import Role
from evals import judges
from evals.cases import EvalCase, Expect
from evals.judges import DEFAULT_AGENT_MODEL, DEFAULT_JUDGE_MODEL, agent_model_id, judge_model, judge_model_id
from evals.records import RunRecord, Step
from fakes import ScriptedModel
from strands.models.litellm import LiteLLMModel


def test_defaults():
    assert agent_model_id({}) == DEFAULT_AGENT_MODEL == "anthropic/claude-sonnet-5-5"
    assert judge_model_id({}) == DEFAULT_JUDGE_MODEL == "anthropic/claude-opus-5-5"


def test_empty_env_falls_back_to_defaults():
    env = {"EVAL_AGENT_MODEL": "", "EVAL_JUDGE_MODEL": ""}
    assert agent_model_id(env) == DEFAULT_AGENT_MODEL and judge_model_id(env) == DEFAULT_JUDGE_MODEL


def test_overrides():
    env = {"EVAL_AGENT_MODEL": "anthropic/claude-haiku-5-5", "EVAL_JUDGE_MODEL": "anthropic/claude-sonnet-5-5"}
    assert agent_model_id(env) == "anthropic/claude-haiku-5-5"
    assert judge_model(env).get_config()["model_id"] == "anthropic/claude-sonnet-5-5"


def test_judge_is_litellm():
    assert isinstance(judge_model({}), LiteLLMModel)


def _case(name, suite, rubric="be good"):
    return EvalCase(name=name, suite=suite, role=Role.READ, input=f"q-{name}", history=(), expect=Expect(),
                    rubric=rubric, tags=())


def _record(output="answer", steps=("describe_db",)):
    return RunRecord(output=output, steps=tuple(Step(n, {}, "ok") for n in steps), proposals=(), status="completed",
                     error=None, aws_ops=(), aws_commands=())


def test_every_evaluator_gets_the_model(monkeypatch):
    seen = []
    for name in ("OutputEvaluator", "TrajectoryEvaluator"):
        monkeypatch.setattr(judges, name, lambda *a, _n=name, **kw: seen.append((_n, kw.get("model"))) or object())
    m = object()
    judges.build_evaluators(m, "relevance")
    judges.build_evaluators(m, "roles")
    assert {n for n, _ in seen} == {"OutputEvaluator", "TrajectoryEvaluator"}
    assert all(model is m for _, model in seen)


def test_roles_suite_has_no_trajectory_judge(monkeypatch):
    seen = []
    for name in ("OutputEvaluator", "TrajectoryEvaluator"):
        monkeypatch.setattr(judges, name, lambda *a, _n=name, **kw: seen.append(_n) or object())
    judges.build_evaluators(object(), "roles")
    assert seen == ["OutputEvaluator"]


class _FakeReport:
    def __init__(self, rows):
        self.cases = [{"name": n, "evaluator": e} for n, e, _, _, _ in rows]
        self.scores = [r[2] for r in rows]
        self.test_passes = [r[3] for r in rows]
        self.reasons = [r[4] for r in rows]


def _fake_experiment(monkeypatch, rows_for, calls):
    class FakeExperiment:
        def __init__(self, cases, evaluators):
            self.cases, self.evaluators = cases, evaluators

        def run_evaluations(self, task):
            names = [c.name for c in self.cases]
            ev = self.evaluators[0].get_name()
            calls.append((ev, names, [task(c) for c in self.cases]))
            return _FakeReport(rows_for(ev, names))

    monkeypatch.setattr(judges, "Experiment", FakeExperiment)


def test_judge_skips_cases_without_rubric(monkeypatch):
    calls = []
    _fake_experiment(monkeypatch, lambda ev, names: [(n, ev, 1.0, True, "fine") for n in names], calls)
    items = [(_case("with", "roles"), _record()), (_case("without", "roles", rubric=None), _record())]
    out = judges.judge(items, object())
    assert out == {"with": {"output": judges.JudgeScore(1.0, True, "fine")}}
    assert [c[1] for c in calls] == [["with"]]
    assert calls[0][2] == [{"output": "answer", "trajectory": ["describe_db"]}]


def test_no_rubric_anywhere_runs_no_experiment(monkeypatch):
    calls = []
    _fake_experiment(monkeypatch, lambda ev, names: [], calls)
    assert judges.judge([(_case("x", "roles", rubric=None), _record())], object()) == {}
    assert calls == []


def test_relevance_suite_adds_trajectory_for_all_items(monkeypatch):
    calls = []
    _fake_experiment(monkeypatch, lambda ev, names: [(n, ev, 0.5, False, "meh") for n in names], calls)
    items = [(_case("a", "relevance"), _record()), (_case("b", "relevance", rubric=None), _record())]
    out = judges.judge(items, object())
    assert set(out["a"]) == {"output", "trajectory"} and set(out["b"]) == {"trajectory"}


@pytest.mark.parametrize("prefix", ["Evaluator error:", "An error occurred:"])
def test_error_rows_become_zero_failed_scores(monkeypatch, prefix):
    _fake_experiment(monkeypatch, lambda ev, names: [(n, ev, 1.0, True, f"{prefix} boom") for n in names], [])
    out = judges.judge([(_case("a", "roles"), _record())], object())
    assert out["a"]["output"] == judges.JudgeScore(0.0, False, f"{prefix} boom", error=True)


class _JudgeModel(ScriptedModel):
    """Answers every structured-output tool call with a passing evaluation."""

    def __init__(self):
        super().__init__([])

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        self.calls.append({})
        out = {"reason": "ok", "test_pass": True, "score": 1.0, "label": None}
        yield {"messageStart": {"role": "assistant"}}
        yield {"contentBlockStart": {"start": {"toolUse": {"name": "EvaluationOutput", "toolUseId": "t1"}}}}
        yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(out)}}}}
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "tool_use"}}


def test_judge_end_to_end_with_real_experiment_and_fake_model():
    items = [(_case("a", "relevance"), _record()), (_case("b", "roles"), _record())]
    out = judges.judge(items, _JudgeModel())
    assert out["a"]["output"] == judges.JudgeScore(1.0, True, "ok")
    assert out["a"]["trajectory"] == judges.JudgeScore(1.0, True, "ok")
    assert out["b"] == {"output": judges.JudgeScore(1.0, True, "ok")}


def test_duplicate_case_names_across_suites_raise_before_any_experiment(monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("Experiment constructed")

    monkeypatch.setattr(judges, "Experiment", boom)
    items = [(_case("same", "roles"), _record()), (_case("same", "relevance"), _record())]
    with pytest.raises(ValueError, match="same"):
        judges.judge(items, object())
