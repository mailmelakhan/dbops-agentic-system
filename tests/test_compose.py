"""docker-compose.yml after part 4 (spec 5, 6): health-analytics replaces the mock in the running stack."""

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
HEALTH = "http://health-analytics:8000"


def services():
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]


def test_mock_backend_not_in_compose():
    svc = services()
    assert "mock-backend" not in svc
    blob = json.dumps(svc).lower()
    assert "mock-backend" not in blob and "mock_backend" not in blob and "mock_time_scale" not in blob
    assert svc["frontend"]["environment"]["HEALTH_URL"] == HEALTH
    assert svc["agent-api"]["environment"]["HEALTH_URL"] == HEALTH
    assert svc["frontend"]["depends_on"]["health-analytics"] == {"condition": "service_healthy"}


def test_health_analytics_service():
    h = services()["health-analytics"]
    assert h["build"]["dockerfile"] == "services/health_analytics/Dockerfile"
    env = h["environment"]
    for var in ("HEALTH_ALERTS_QUEUE_URLS", "HEALTH_ALERTS_TOPIC_ARN", "AWS_PROFILE", "HEALTH_AWS_PROFILE"):
        assert ":?" in env[var], var
    assert env["AWS_PROFILE"].startswith("${HEALTH_AWS_PROFILE:?")
    assert env["AGENT_API_AWS_PROFILE"].startswith("${AWS_PROFILE")
    assert env["EXECUTOR_AWS_PROFILE"].startswith("${EXECUTOR_AWS_PROFILE")
    assert env["DBOPS_HEALTH_CONFIG"] == "/config/health.yaml"
    assert set(h["volumes"]) == {"./config/users.yaml:/config/users.yaml:ro",
                                 "./config/health.yaml:/config/health.yaml:ro",
                                 "~/.aws:/root/.aws:ro", "~/.aws/login:/root/.aws/login"}
    assert h["depends_on"] == {"migrate": {"condition": "service_completed_successfully"}}
    assert "healthz" in json.dumps(h["healthcheck"]["test"])
    assert "ports" not in h
