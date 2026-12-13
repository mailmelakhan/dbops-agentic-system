# Build context: repo root (see docker-compose.yml)
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /uvx /bin/
WORKDIR /app
COPY services/health_analytics/requirements.lock ./services/health_analytics/requirements.lock
RUN uv pip install --system --no-cache -r services/health_analytics/requirements.lock
COPY libs/dbops_core/ ./libs/dbops_core/
RUN uv pip install --system --no-cache --no-deps ./libs/dbops_core
COPY services/health_analytics/ ./services/health_analytics/
RUN uv pip install --system --no-cache --no-deps --no-sources ./services/health_analytics
COPY config/health.yaml /config/health.yaml
COPY scripts/smoke_health.py ./scripts/
EXPOSE 8000
CMD ["uvicorn", "health_analytics.main:build_from_env", "--factory", "--host", "0.0.0.0", "--port", "8000"]
