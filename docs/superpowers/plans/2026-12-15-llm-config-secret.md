# LLM Config From One Live Secret Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** agent-api reads its LiteLLM model and key from `dbops/llm-api-key` at runtime, with a short cache, so the operator can switch models by editing one secret, without deploying or restarting.

**Architecture:** A new `agent_api/llm_config.py` parses the secret and caches it, keeping the last good value. `main.py` hands the Runner a `model_factory` (the Runner already supports one) that builds a `LiteLLMModel` from the current config for each run. Infra stops injecting `LLM_MODEL` and `LLM_API_KEY`, sets `LLM_SECRET_ID`, and grants the task role read on that one secret through `services/agent_api/iam-policy.json`.

**Tech Stack:** Python 3, boto3 Secrets Manager, Strands `LiteLLMModel`, AWS CDK (Python), pytest.

**Spec:** `docs/superpowers/specs/2026-12-15-llm-config-secret-design.md`

## Global Constraints

- Secret JSON: `{"model": ..., "api_key": ..., "api_base": ...}`. Only `api_key` is required. `model` falls back to `LLM_MODEL`, then to the default. A value that is not a JSON object is the key alone.
- Env: `LLM_SECRET_ID` (unset means env-only, exactly as today) and `LLM_SECRET_TTL_S` (default `60`).
- Startup: an unreadable or invalid secret means the service refuses to start. Later, a failed refresh keeps the last good config, logs a warning, and retries after the TTL.
- Never log the key.
- Secrets Manager client: connect timeout 2 s, read timeout 3 s, 2 attempts.
- Task-role grant: `secretsmanager:GetSecretValue` on `arn:aws:secretsmanager:HOME_REGION:ACCOUNT_ID:secret:dbops/llm-api-key-??????` only.
- `llmModel` in CDK context is now an error that names the secret.
- Local compose and the evals are unchanged.

## Review Focus

- **The agent's own `call_aws` tool runs with the same task role.** `aws secretsmanager get-secret-value --secret-id dbops/llm-api-key` must be refused by the guard. Add that row to the guard tests.
- **A bad edit to the secret after startup** (not JSON-or-string, or an empty key) keeps the old config. Chat keeps working.
- **The model changes mid-session.** New runs use the new model. Runs already in progress are untouched, because the model is built once per run.
- **The secret is still today's plain string** (a DeepSeek key) and `LLM_MODEL` is unset in AWS. The config falls back to the default model `deepseek/deepseek-chat`, so production keeps working until the secret is rewritten.
- **Concurrent runs refresh at the same moment.** A lock means one fetch, not a burst.

---

### Task 1: agent-api reads the live config

**Files:**
- Create: `services/agent_api/src/agent_api/llm_config.py`
- Modify: `services/agent_api/src/agent_api/settings.py` (add `llm_secret_id: str`, `llm_secret_ttl_s: float`)
- Modify: `services/agent_api/src/agent_api/agent_factory.py` (add `litellm_model(cfg: LlmConfig) -> LiteLLMModel`)
- Modify: `services/agent_api/src/agent_api/main.py`
- Test: `services/agent_api/tests/test_llm_config.py`, plus `tests/test_guard.py` (one row)

**Interfaces (produced):**
- `LlmConfig(model: str, api_key: str = "", api_base: str = "")` (frozen dataclass)
- `parse_secret(text: str, fallback_model: str) -> LlmConfig`: raises `ValueError` for an empty key, a non-string field, or an empty value.
- `LlmConfigSource(fetch: Callable[[], str] | None, fallback: LlmConfig, ttl_s: float = 60.0, clock=time.monotonic)` with `.current() -> LlmConfig`. When `fetch is None`, `current()` returns `fallback`.
- `secret_fetcher(secret_id: str) -> Callable[[], str]`

- [ ] Write the failing tests:
  - JSON with all three fields.
  - JSON with the key only (model from fallback).
  - A plain string (key only, stripped).
  - `{"api_key": ""}` raises, `{"model": 5, ...}` raises, and `""` raises.
  - A cached value is not refetched before the TTL and is refetched after it (fake clock).
  - A failing fetch after a good one returns the old config and logs a warning without the key.
  - A first fetch failing raises.
  - Bad JSON after a good config keeps the good config.
  - `fetch=None` returns the fallback.
  - The model id comes from the config: `litellm_model(...).config["model_id"] == cfg.model`.
  - Guard row: `aws secretsmanager get-secret-value --secret-id dbops/llm-api-key` → "operation not allowed: secretsmanager get-secret-value".
- [ ] Run `uv run pytest -q services/agent_api/tests/test_llm_config.py` and confirm it fails because the module is missing.
- [ ] Implement. The source holds a `threading.Lock` around the refresh. When the model changes, log `LLM model now <model>`, without the key.
- [ ] Wire `main.py`:
  - Build the source.
  - If `LLM_SECRET_ID` is set, call `source.current()` once at startup. Otherwise run `check_llm_credentials` as today.
  - Pass `model_factory=lambda: litellm_model(source.current())` to `Runner`.
- [ ] Run `uv run pytest -q services/agent_api` and `uv run ruff check services/agent_api`. Both must pass.
- [ ] Commit.

### Task 2: infra uses the secret

**Files:**
- Modify: `infra/dbops_infra/services.py`. agent-api's secrets become `("DBOPS_INTERNAL_TOKEN",)`. Its env drops `LLM_MODEL` and adds `LLM_SECRET_ID: "dbops/llm-api-key"`.
- Modify: `infra/dbops_infra/app_stack.py`. Drop the `LlmApiKey` import and its `secret_table` entry. Move `LLM_SECRET_NAME` to `services.py` if it is still used.
- Modify: `infra/dbops_infra/context.py`. Drop the `llm_model` field and `DEFAULT_LLM_MODEL`. If `llmModel` is set, add the problem `llmModel: no longer a context value; set the model in the dbops/llm-api-key secret ({"model": ..., "api_key": ...})`.
- Modify: `services/agent_api/iam-policy.json` (Sid `ReadLlmConfigSecret`).
- Modify: `infra/cdk.context.json` and `infra/cdk.context.example.json` (drop `llmModel`), and `README.md` (the context table, deployment step 4, and a short "Switching the LLM" note).
- Test: `infra/tests/test_services.py`

- [ ] Update the tests first:
  - agent-api's ECS secrets are `{"DB_USER", "DB_PASSWORD", "DBOPS_INTERNAL_TOKEN"}`.
  - No execution role mentions `dbops/llm-api-key`.
  - `agent["LLM_SECRET_ID"] == "dbops/llm-api-key"` and `"LLM_MODEL" not in agent`.
  - `make_app(llmModel="x")` raises `ValueError` matching `llmModel.*dbops/llm-api-key`.
  - The task-role-matches-policy-file test covers the new statement.
- [ ] Run `uv run pytest -q infra/tests/test_services.py` and confirm the new assertions fail.
- [ ] Implement, then run `uv run pytest -q` (whole repo) and `uv run ruff check .`. Both must pass.
- [ ] Commit.
