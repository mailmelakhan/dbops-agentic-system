"""The /logout Lambda behind the load balancer (login design §5.2): it ends the load-balancer session by expiring
its cookie shards and the Cognito session by redirecting to Cognito's /logout endpoint."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

HANDLER = Path(__file__).parents[1] / "lambda" / "logout" / "index.py"

ENV = {
    "COGNITO_BASE_URL": "https://dbops-111111111111.auth.eu-west-1.amazoncognito.com",
    "COGNITO_CLIENT_ID": "abc123client",
    "APP_HOST": "dbops.example.com",
}

# What the load balancer sends with lambda.multi_value_headers.enabled=true.
EVENT = {
    "requestContext": {"elb": {"targetGroupArn": "arn:aws:elasticloadbalancing:eu-west-1:111111111111:targetgroup/x/y"}},
    "httpMethod": "GET",
    "path": "/logout",
    "multiValueQueryStringParameters": {},
    "multiValueHeaders": {"host": ["dbops.example.com"], "cookie": ["AWSELBAuthSessionCookie-0=abc"]},
    "body": "",
    "isBase64Encoded": False,
}


def _load():
    spec = importlib.util.spec_from_file_location("logout_index", HANDLER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def handler(monkeypatch):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    return _load().handler


def test_logout_lambda_expires_cookies_and_redirects(handler):
    response = handler(EVENT, None)
    assert response["statusCode"] == 302
    assert response["statusDescription"] == "302 Found"
    assert response["isBase64Encoded"] is False
    headers = response["multiValueHeaders"]
    assert "headers" not in response  # multi-value mode: a single-value map would be ignored

    (location,) = headers["Location"]
    url = urlsplit(location)
    assert (url.scheme, url.netloc, url.path) == ("https", "dbops-111111111111.auth.eu-west-1.amazoncognito.com",
                                                  "/logout")
    assert parse_qs(url.query) == {"client_id": ["abc123client"], "logout_uri": ["https://dbops.example.com/"]}

    assert headers["Set-Cookie"] == [
        f"AWSELBAuthSessionCookie-{i}=; Max-Age=-1; Path=/; Secure; HttpOnly" for i in range(4)
    ]
    assert headers["Cache-Control"] == ["no-store"]


def test_logout_lambda_ignores_the_request_host(handler):
    """The logout_uri comes from configuration, never from the Host header a client controls."""
    event = {**EVENT, "multiValueHeaders": {"host": ["evil.example.net"]}}
    (location,) = handler(event, None)["multiValueHeaders"]["Location"]
    assert parse_qs(urlsplit(location).query)["logout_uri"] == ["https://dbops.example.com/"]


def test_logout_lambda_fails_loudly_without_configuration(monkeypatch):
    for key in ENV:
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(KeyError):
        _load().handler(EVENT, None)
