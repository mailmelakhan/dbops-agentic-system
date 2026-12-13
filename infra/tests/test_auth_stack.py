"""DbOpsAuth: the Cognito user pool, app client, groups and domain (login design §5.2, deployment design §5.1)."""

from __future__ import annotations

from aws_cdk.assertions import Template
from dbops_infra.auth_stack import DbOpsAuth
from dbops_infra.context import DbOpsContext
from infra_fakes import ACCOUNT, make_app

TWELVE_HOURS_MIN = 12 * 60


def _auth(**overrides) -> DbOpsAuth:
    app = make_app(**overrides)
    return DbOpsAuth(app, "DbOpsAuth", ctx=DbOpsContext.from_app(app))


def _pool(t: Template) -> dict:
    (pool,) = t.find_resources("AWS::Cognito::UserPool").values()
    return pool


def _client(t: Template) -> dict:
    (client,) = t.find_resources("AWS::Cognito::UserPoolClient").values()
    return client["Properties"]


def test_pool_mfa_required_totp_no_self_signup():
    t = Template.from_stack(_auth())
    pool = _pool(t)
    props = pool["Properties"]
    assert props["MfaConfiguration"] == "ON"
    assert props["EnabledMfas"] == ["SOFTWARE_TOKEN_MFA"]
    assert props["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True
    email = [a for a in props["Schema"] if a["Name"] == "email"]
    assert email and email[0]["Required"] is True
    # short usernames, not email-as-username
    assert "UsernameAttributes" not in props
    assert props["UsernameConfiguration"] == {"CaseSensitive": False}
    # threat protection stays off (login design §5.2)
    assert "UserPoolAddOns" not in props or props["UserPoolAddOns"].get("AdvancedSecurityMode") == "OFF"
    assert pool["DeletionPolicy"] == "Retain"


def test_client_token_validity_12h_code_flow_secret():
    props = _client(Template.from_stack(_auth()))
    assert props["GenerateSecret"] is True
    assert props["AllowedOAuthFlows"] == ["code"]
    assert props["AllowedOAuthFlowsUserPoolClient"] is True
    assert sorted(props["AllowedOAuthScopes"]) == ["email", "openid", "profile"]
    assert props["SupportedIdentityProviders"] == ["COGNITO"]
    # the minimum the load balancer needs: no SRP, custom or password auth
    assert props["ExplicitAuthFlows"] == ["ALLOW_REFRESH_TOKEN_AUTH"]
    validity = {k: props[k] for k in ("AccessTokenValidity", "IdTokenValidity", "RefreshTokenValidity")}
    units = props["TokenValidityUnits"]
    in_minutes = {
        k: v * {"minutes": 1, "hours": 60, "days": 24 * 60}[units[k.replace("Validity", "")]]
        for k, v in validity.items()
    }
    assert in_minutes == {k: TWELVE_HOURS_MIN for k in validity}


def test_groups_and_domain():
    auth = _auth()
    t = Template.from_stack(auth)
    names = {g["Properties"]["GroupName"] for g in t.find_resources("AWS::Cognito::UserPoolGroup").values()}
    assert names == {"READ", "SAFE-WRITE", "PRIVILEGED"}
    t.has_resource_properties("AWS::Cognito::UserPoolDomain", {"Domain": f"dbops-{ACCOUNT}"})
    assert auth.pool is not None and auth.client is not None and auth.domain is not None


def test_callback_urls_from_domain_name_and_override_hook():
    props = _client(Template.from_stack(_auth(domainName="dbops.example.com")))
    assert props["CallbackURLs"] == ["https://dbops.example.com/oauth2/idpresponse"]
    assert props["LogoutURLs"] == ["https://dbops.example.com/"]

    auth = _auth()
    auth.set_oauth_urls(callback_urls=["https://lb.example/oauth2/idpresponse"], logout_urls=["https://lb.example/"])
    props = _client(Template.from_stack(auth))
    assert props["CallbackURLs"] == ["https://lb.example/oauth2/idpresponse"]
    assert props["LogoutURLs"] == ["https://lb.example/"]


def test_no_example_com_callback():
    props = _client(Template.from_stack(_auth()))
    assert "example.com" not in str(props.get("CallbackURLs"))
