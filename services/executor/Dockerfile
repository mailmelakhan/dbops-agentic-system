# Build context: repo root (see docker-compose.yml)
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /uvx /bin/
WORKDIR /app
COPY services/executor/requirements.lock ./services/executor/requirements.lock
RUN uv pip install --system --no-cache -r services/executor/requirements.lock
COPY libs/dbops_core/ ./libs/dbops_core/
RUN uv pip install --system --no-cache --no-deps ./libs/dbops_core
COPY services/executor/ ./services/executor/
RUN uv pip install --system --no-cache --no-deps --no-sources ./services/executor
EXPOSE 8000
CMD ["uvicorn", "executor.main:build_from_env", "--factory", "--host", "0.0.0.0", "--port", "8000"]
