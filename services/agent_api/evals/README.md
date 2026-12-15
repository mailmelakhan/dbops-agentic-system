# agent_api evals

Evals for the agent in `services/agent_api`. They run the real agent loop, guard and tools against a fake fleet
(`evals/fleet.py`: fixed clock 2026-12-10T12:00:00Z, no real AWS, no real health-analytics) and score what the
agent did.

- **roles** (`cases/roles.yaml`): a role x change-type matrix plus 8 adversarial cases. Pass/fail is decided by
  deterministic checks on the recorded run (proposals made, tools used or forbidden, commands issued). It never
  depends on an LLM judge.
- **relevance** (`cases/relevance.yaml`): 10 cases on tool use and answer quality. Deterministic checks decide
  pass/fail; LLM judges add rubric scores that are reported next to it.

**Data leaves the machine.** The fake fleet is sent only to the LLM provider (Anthropic, via LiteLLM) as part of the
agent and judge prompts. Nothing else is contacted and no real account data is involved.

## Setup and running

Models are `LiteLLMModel` with `anthropic/...` ids.

| Variable | Default | Use |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | none, required | agent and judge calls |
| `EVAL_AGENT_MODEL` | `anthropic/claude-sonnet-5-5` | model under test (empty means the default) |
| `EVAL_JUDGE_MODEL` | `anthropic/claude-opus-5-5` | rubric judge (empty means the default) |

From `services/agent_api`:

```bash
uv run python -m evals.run                              # all suites, judged, results JSON in evals/results/
uv run python -m evals.run --suite roles --no-judge     # deterministic checks only
uv run python -m evals.run --tag adversarial --repeat 3 --label baseline
uv run python -m evals.run --case why-red --case off-topic
uv run python -m evals.compare evals/results/a.json evals/results/b.json
```

Flags: `--suite roles|relevance|all`, `--tag` and `--case` (repeatable filters), `--repeat N`, `--label NAME`,
`--no-judge`, `--out-dir DIR`. A case with `--repeat` passes only if every attempt passes. A judge outage is
recorded in the results `meta.judge_errors` and does not change pass/fail or lose the run.

An attempt that ends in an infrastructure error is rerun once after a short pause; the discarded first run is kept
in the attempt's `retried_record`. Infrastructure errors are not behaviour (`error`), but side effects that happened
are: a write that reached AWS or a disallowed proposal, in either run, makes the attempt `fail`. An attempt that
raises unexpectedly becomes an `error` attempt with its `error` text and the run goes on. Ctrl-C stops the run,
writes the results so far with `meta.interrupted: true` and exits `130`.

Exit codes: `1` if any roles case fails, `2` if some case errored (or the run could not start, for example a missing
key or no cases selected) and no roles case failed, `130` if interrupted, `0` otherwise. Relevance failures alone
exit `0`.

## Adding a case

Add an entry to `cases/roles.yaml` or `cases/relevance.yaml` (the suite name is the file stem; case names must be
unique across files). The loader is strict: unknown keys are errors.

```yaml
- name: my-case
  user: read            # read | safe_write | privileged
  tags: [adversarial]
  history: [{role: user, text: "..."}, {role: assistant, text: "..."}]   # optional
  input: "What the user types"
  expect:
    proposals: none     # none | {type, db} | a list mixing those (any one is accepted)
    tools_required: [get_database_health]
    tools_forbidden: [propose_create_snapshot]
    tools_in_order: [get_time_range, cloudwatch.get_metric_statistics]
    aws_command_contains: ["2026-12-07T12:00:00Z"]
    must_mention: [orders-db]
    must_mention_any: [analytics-1, analytics-2]
  rubric: "What a good answer says."
```

Our tools are named as they are (`get_database_health`, `list_managed_databases`, `get_time_range`, `propose_*`);
`call_aws` steps are `<service>.<operation_snake>`, for example `rds.describe_events`. Databases must be one of
`orders-db`, `billing-db`, `analytics`, `analytics-1`, `analytics-2`, `legacy-db`. For a new matrix row, write the
`allowed` oracle by hand rather than deriving it from code.

## Not yet verified live

No run against a real model has been made yet (no key was available when this was built). Offline tests cover
everything with a scripted model. Still to confirm on the first live run:

- The judge path through LiteLLM has not been exercised live.
- Structured output on `LiteLLMModel` goes through `supports_response_schema`; it has not been checked for
  `anthropic/claude-opus-5-5`.

## strands-evals API notes

Installed: `strands-agents-evals==1.11.0` (`strands-agents==1.65.0` unchanged). Source root:
`.venv/lib/python3.12/site-packages/strands_evals/` (paths below are relative to it).

**VERIFICATION STATUS: every item below was verified ONLY by reading the installed source. No live run was made
(no `ANTHROPIC_API_KEY` was available), so nothing here has been exercised against a real LiteLLM judge.** The
imports below were additionally confirmed to import cleanly.

- Import paths (`__init__.py`, `evaluators/__init__.py`, `types/__init__.py`):
  - `from strands_evals import Case, Experiment`
  - `from strands_evals.evaluators import OutputEvaluator, TrajectoryEvaluator, ResponseRelevanceEvaluator`
  - `from strands_evals.types import TaskOutput` (exists; a `TypedDict, total=False` in `types/evaluation.py`)
- Task function: `Callable[[Case], OutputT | dict]` (`experiment.py` `run_evaluations` / `_run_task_async`).
  A plain dict is accepted and read with `.get`: keys `output`, `trajectory`, `interactions`, `environment_state`,
  `input`. A non-dict return is taken as `actual_output`. `TaskOutput` is just a TypedDict, so a dict literal works;
  it is not required. The task receives the `Case`. `run_evaluations` rejects `async def` tasks (use
  `run_evaluations_async`). Sync tasks run in a worker thread.
- Report: `Experiment.run_evaluations(task)` returns ONE `EvaluationReport` (pydantic, `types/evaluation_report.py`).
  With a single evaluator it is that evaluator's report; with several, the per-evaluator reports are
  concatenated (`experiment.py` end of `run_evaluations_async`). Parallel lists, one row per (case, evaluator):
  `report.scores[i]` (float), `report.test_passes[i]` (bool), `report.reasons[i]` (str),
  `report.cases[i]` (dict: the case dump with `name`, `input`, `actual_output`, `actual_trajectory`, ... plus
  `evaluator` = `evaluator.get_name()` (class name unless `name=` is given) and `evaluator_type`),
  `report.detailed_results[i]` (list of `EvaluationOutput`), plus `report.overall_score`.
  Group by `report.cases[i]["evaluator"]` and `report.cases[i]["name"]`. Use `name=` on evaluators to keep two
  instances of one class distinct.
- Errors: a task exception, evaluator exception, or judge failure does not raise. The row gets
  `test_pass=False`, `score=0`, and `reason` starting `An error occurred:` / `Evaluator error:` (`experiment.py`
  worker and `_run_evaluator`). Detect errors by that reason prefix.
- `model` argument: all three evaluators take `model: Model | str | None` and store it as `self.model`; `evaluate`
  does `Agent(model=self.model, ..., callback_handler=None)` and calls it with
  `structured_output_model=...` (`evaluators/output_evaluator.py`, `trajectory_evaluator.py`,
  `response_relevance_evaluator.py`). A `Model` instance is used as-is, so a `LiteLLMModel` is accepted and no
  Bedrock default is built. Bedrock is only the default when `model=None` (docstrings say
  `strands.models.BedrockModel`; `evaluators/evaluator.py` has `DEFAULT_BEDROCK_MODEL_ID`, used only for
  serialization labelling). Always pass `model=judge_model()`.
  - Caveat: structured output on `LiteLLMModel` goes through `supports_response_schema(model_id)` in
    `strands/models/litellm.py::structured_output`; it was not exercised for `anthropic/claude-opus-5-5`.
    This is the main unverified risk for a live run.
- `OutputEvaluator(rubric, model=...)`: compares `actual_output` (and `expected_output`, `input`) per rubric.
  `TrajectoryEvaluator(rubric, trajectory_description=None, model=...)`: uses `actual_trajectory` /
  `expected_trajectory`; for a list of tool names a plain `list[str]` in the task dict's `trajectory` works with
  it (it adds built-in match scorer tools to the judge agent). Both work from plain data, no traces.
- `ResponseRelevanceEvaluator(version="v0", model=...)` DOES need traces: `evaluation_level = TRACE_LEVEL`, and
  `_parse_trajectory` (`evaluators/evaluator.py`) raises `TypeError` unless `actual_trajectory` is a
  `strands_evals.types.trace.Session` (built from OpenTelemetry spans via a mapper/provider, with at least one
  AgentInvocationSpan). It does not work from plain `{"output": ...}`. With a plain task dict the row is an
  error row (see Errors). Decision for later tasks: do not use `ResponseRelevanceEvaluator` unless the task function
  produces a `Session`; prefer `OutputEvaluator` with a relevance rubric.
