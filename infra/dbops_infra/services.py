"""What each DB Ops service needs on ECS (deployment design §5.2): image, size, port, health check and environment.

Environment = the docker-compose.yml values minus every ``*_AWS_PROFILE``, ``DATABASE_URL``, ``DBOPS_USERS_FILE``
and ``DBOPS_SERVICE_TOKEN`` (local mode only), plus ``AUTH_MODE=cognito`` and the Cognito IDs. Config files
(health.yaml, prices.yaml) are baked into the images at their default paths, so no ``*_FILE``/``*_CONFIG`` here.
Secrets are listed by name only; DbOpsApp maps them to Secrets Manager.
"""

from __future__ import annotations

from dataclasses import dataclass

from .context import DbOpsContext

LLM_SECRET_NAME = "dbops/llm-api-key"  # entered once by the operator: {"model": ..., "api_key": ...}

SERVICE_PORT = 8000
FRONTEND_PORT = 8501
NAMESPACE = "dbops"

AWS_MCP_ENDPOINT = "https://aws-mcp.us-east-1.api.aws/mcp"


@dataclass(frozen=True)
class ServiceSpec:
    name: str  # ECS service name, Service Connect name, ECR repo dbops/<name>
    desired: int
    cpu: int
    memory: int
    port: int
    health_path: str
    secrets: tuple[str, ...] = ()  # names out of DbOpsApp's secret table
    db: bool = False  # gets DB_* and Postgres access
    health_start_period_s: int = 60
    service_connect_server: bool = True  # registers <name>:8000 in the namespace (the frontend is a client only)
    # Rolling deploys keep full capacity (start the new task, then stop the old) except for the executor.
    min_healthy_percent: int = 100
    max_healthy_percent: int = 200

    @property
    def family(self) -> str:
        return f"dbops-{self.name}"

    def health_check_command(self) -> list[str]:
        # The images are python:3.12-slim without curl; same probe as docker-compose.yml.
        url = f"http://localhost:{self.port}{self.health_path}"
        return ["CMD", "python", "-c", f"import urllib.request; urllib.request.urlopen('{url}', timeout=4)"]


FRONTEND = ServiceSpec("frontend", desired=2, cpu=512, memory=1024, port=FRONTEND_PORT,
                       health_path="/_stcore/health", service_connect_server=False)
AGENT_API = ServiceSpec("agent-api", desired=1, cpu=1024, memory=2048, port=SERVICE_PORT, health_path="/healthz",
                        secrets=("DBOPS_INTERNAL_TOKEN",), db=True)
# Exactly one executor: ECS stops the old task before starting the new one. Until the new task holds the
# singleton advisory lock it answers /healthz with 503, so the start period covers the old task's lock release.
EXECUTOR = ServiceSpec("executor", desired=1, cpu=512, memory=1024, port=SERVICE_PORT, health_path="/healthz",
                       db=True, health_start_period_s=120, min_healthy_percent=0, max_healthy_percent=100)
HEALTH_ANALYTICS = ServiceSpec("health-analytics", desired=1, cpu=512, memory=1024, port=SERVICE_PORT,
                               health_path="/healthz", secrets=("DBOPS_INTERNAL_TOKEN",), db=True)

SPECS: tuple[ServiceSpec, ...] = (FRONTEND, AGENT_API, EXECUTOR, HEALTH_ANALYTICS)

# Who calls whom on 8000 (Service Connect); the security groups allow exactly these.
CALLERS: dict[str, tuple[str, ...]] = {
    "agent-api": ("frontend",),
    "executor": ("frontend",),
    "health-analytics": ("frontend", "agent-api"),
}


# The dbops-smoke task's command: GET every ``name=url`` in $SMOKE_URLS (space-separated); exit 1 if any fails.
SMOKE_PROBE = (
    "import os, sys, urllib.request\n"
    "bad = 0\n"
    "for item in os.environ['SMOKE_URLS'].split():\n"
    "    name, _, url = item.partition('=')\n"
    "    try:\n"
    "        with urllib.request.urlopen(url, timeout=5) as r:\n"
    "            print(name, url, r.status, flush=True)\n"
    "    except Exception as e:\n"
    "        print(name, url, 'FAILED', e, flush=True)\n"
    "        bad += 1\n"
    "sys.exit(1 if bad else 0)\n"
)


def url(name: str) -> str:
    return f"http://{name}:{SERVICE_PORT}"


def check_service_context(ctx: DbOpsContext) -> None:
    """Context values DbOpsApp needs beyond Task 12's; mirrors the services' own startup checks so a bad value fails
    at synth, not as a crash loop."""
    problems = []
    if not ctx.image_tag:
        problems.append("imageTag: missing; DbOpsApp needs the image tag (the commit SHA): -c imageTag=<sha>")
    if not ctx.health_alerts_topic_arn:
        problems.append("healthAlertsTopicArn: missing; the home-region TopicArn output of infra/health-alerts.yaml")
    missing = [r for r in ctx.dbops_aws_regions if r not in ctx.health_alerts_queue_urls]
    if missing:
        problems.append(f"healthAlertsQueueUrls: no queue URL for region(s) {', '.join(missing)} "
                        "(the QueueUrl output of infra/health-alerts.yaml in each region)")
    if not ctx.service_task_definition_arns and not ctx.bootstrap:
        problems.append(
            "serviceTaskDefinitionArns: missing; give the task-definition revision ARN each service runs now "
            '(-c serviceTaskDefinitionArns=\'{"frontend": "arn:...", ...}\'), or -c bootstrap=true for the first '
            "deploy (services are created with 0 tasks until the pipeline has migrated the database)"
        )
    if problems:
        raise ValueError("Bad or missing CDK context values for DbOpsApp:\n  - " + "\n  - ".join(problems))


def environment(spec: ServiceSpec, ctx: DbOpsContext, *, cognito: dict[str, str], db: dict[str, str]) -> dict[str, str]:
    env: dict[str, str] = {"AUTH_MODE": "cognito", **cognito}
    regions = ",".join(ctx.dbops_aws_regions)
    scope = {"DBOPS_SCOPE_TAG_KEY": "dbops:managed", "DBOPS_SCOPE_TAG_VALUE": "true", "DBOPS_AWS_REGIONS": regions}
    if spec.db:
        env |= db
    if spec.name == "frontend":
        env |= {"AGENT_API_URL": url("agent-api"), "EXECUTOR_URL": url("executor"),
                "HEALTH_URL": url("health-analytics")}
    elif spec.name == "agent-api":
        env |= scope | {
            # model, key and endpoint are read live from this secret (services/agent_api/iam-policy.json grants it)
            "LLM_SECRET_ID": LLM_SECRET_NAME,
            "AWS_MCP_ENDPOINT": AWS_MCP_ENDPOINT,
            "AWS_MCP_MODE": "self-hosted",
            "HEALTH_URL": url("health-analytics"),
        }
    elif spec.name == "executor":
        env |= scope | {
            "EXECUTOR_WORKERS": "4",
            "RESTORE_TEST_TIMEOUT_MINUTES": "60",
            "SNAPSHOT_TIMEOUT_HOURS": "12",
            "MODIFY_TIMEOUT_HOURS": "3",
        }
    elif spec.name == "health-analytics":
        env |= scope | {
            "DBOPS_ENV_TAG_KEY": "env",
            "HEALTH_POLL_SECONDS": "300",
            "HEALTH_ALERTS_QUEUE_URLS": ctx.health_alerts_queue_urls_env,
            "HEALTH_ALERTS_TOPIC_ARN": ctx.health_alerts_topic_arn or "",
        }
    return env
