# LLM model and key from one live secret — design

## Why

Switching the agent's model means editing `llmModel` in `infra/cdk.context.json` and deploying.
Separately, the operator also has to update the key in the `dbops/llm-api-key` secret.
During the window between the two changes, the model and key don't match, and chat fails.
The operator wants to switch model and key in one step, and see the change without deploying or restarting anything.

## Goals

- `dbops/llm-api-key` holds the model and the key together, so both always change together.
- agent-api reads the secret itself, and a change reaches new chats within about a minute, with no deploy and no restart.
- Today's plain-string secret keeps working until the operator rewrites it.

## Non-goals

- Changing the model of a chat that is already running. It keeps the config it started with.
- Changing how local docker-compose and the evals are configured. They keep `LLM_MODEL` / `ANTHROPIC_API_KEY` env vars.
- Any other service, or secret rotation.

## Approaches

1. **Restart to apply.** ECS injects the secret as env vars, and after a change the operator forces a new deployment of agent-api. This is small and mostly infra work, but every change needs a restart.
2. **Truly live (chosen by the operator).** agent-api reads the secret through Secrets Manager and caches it for a short time. Changes need no restart. The cost is a small runtime module, a read permission, and the credential check running on each new chat.

## Design

**Secret value.**
- JSON: `{"model": "anthropic/claude-sonnet-5-5", "api_key": "sk-ant-...", "api_base": "..."}`. Only `api_key` is required.
- `model` falls back to `LLM_MODEL`, then to the built-in default. `api_base` is optional.
- A value that is not a JSON object is read as the key alone. That keeps today's plain-string secret working.

**agent-api.**
- When `LLM_SECRET_ID` is set, the LLM config comes from that secret. When it is not set, it comes from env, exactly as today.
- The secret is cached for `LLM_SECRET_TTL_S` (default 60).
- Each new run builds its model from the current config. The credential check (`check_llm_credentials`) runs on that config, so a model without a key fails the run with the same message startup gives.
- **Startup:** agent-api reads the secret once. If it can't read it, or the config fails the credential check, it refuses to start, as today.
- **A failed refresh** (network, throttling, the secret is not JSON-or-string, or `api_key` is empty): agent-api keeps the last good config, logs a warning, and tries again after the next TTL. A bad edit never takes chat down.
- **A wrong but well-formed key** fails the first model call, and the run ends with "The language model call failed: …", as today.
- Secrets Manager calls use short timeouts, so a slow read can't hang a run.

**Infra (`DbOpsApp`).**
- agent-api gets the env var `LLM_SECRET_ID=dbops/llm-api-key`.
- It loses `LLM_MODEL` and the ECS-injected `LLM_API_KEY`.
- Its task role gets `secretsmanager:GetSecretValue` on that one secret.
- `llmModel` is no longer a context value. If it is still set, synth fails and says the model now lives in the secret.
- `cdk.context.json`, `cdk.context.example.json` and the README deployment steps are updated to match.

**Operator, once after deploy:** rewrite `dbops/llm-api-key` as the JSON above.

## Left to the builder

- Module layout, and how the config is passed into the Runner (it already takes a `model_factory`).
- Thread safety of the cache.
- Test shape, and exact log wording.
