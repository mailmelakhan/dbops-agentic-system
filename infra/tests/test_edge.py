"""DbOpsApp, edge part: the load balancer with Cognito sign-in, /logout, WAF, the domain and the ops alarms
(deployment design §5.4, §5.5 and §9; login design §5.2)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
from aws_cdk.assertions import Template
from dbops_infra.context import DbOpsContext
from dbops_infra.main import build_stacks, main
from infra_fakes import ACCOUNT, APP, PINNED_ARNS, PUBLIC, REGION, make_app

REPO = Path(__file__).parents[2]
SCRIPT = REPO / "scripts" / "self-signed-cert.sh"

CERT_ARN = f"arn:aws:acm:{REGION}:{ACCOUNT}:certificate/11111111-2222-3333-4444-555555555555"
LB_DNS = f"dbops-1234567890.{REGION}.elb.amazonaws.com"
WITH_CERT = {"certificateArn": CERT_ARN, "lbDnsName": LB_DNS}
DOMAIN = "dbops.example.com"
ZONE = "Z0123456789ABCDEFGHIJ"
SERVICES = ("frontend", "agent-api", "executor", "health-analytics")


def _templates(**overrides) -> dict[str, Template]:
    app = make_app(**overrides)
    stacks = build_stacks(app, DbOpsContext.from_app(app))
    return {name: Template.from_stack(stack) for name, stack in stacks.items()}


@pytest.fixture(scope="module")
def plain() -> dict[str, Template]:
    return _templates()


@pytest.fixture(scope="module")
def https() -> dict[str, Template]:
    return _templates(**WITH_CERT)


@pytest.fixture(scope="module")
def domain() -> dict[str, Template]:
    return _templates(domainName=DOMAIN, hostedZoneId=ZONE)


# --------------------------------------------------------------------------- helpers


def _of_type(t: Template, kind: str) -> dict[str, dict]:
    return t.find_resources(kind)


def _listeners(t: Template) -> dict[int, tuple[str, dict]]:
    """port -> (logical id, properties)."""
    return {r["Properties"]["Port"]: (lid, r["Properties"]) for lid, r in _of_type(t, "AWS::ElasticLoadBalancingV2::"
                                                                                     "Listener").items()}


def _target_groups(t: Template) -> dict[str, dict]:
    return {lid: r["Properties"] for lid, r in _of_type(t, "AWS::ElasticLoadBalancingV2::TargetGroup").items()}


def _frontend_tg(t: Template) -> tuple[str, dict]:
    (found,) = [(lid, p) for lid, p in _target_groups(t).items() if p.get("TargetType") == "ip"]
    return found


def _lambda_tg(t: Template) -> tuple[str, dict]:
    (found,) = [(lid, p) for lid, p in _target_groups(t).items() if p.get("TargetType") == "lambda"]
    return found


def _attrs(props: dict, key: str = "TargetGroupAttributes") -> dict[str, str]:
    return {a["Key"]: a["Value"] for a in props.get(key, [])}


def _services(t: Template) -> dict[str, dict]:
    return {r["Properties"]["ServiceName"]: r["Properties"] for r in _of_type(t, "AWS::ECS::Service").values()}


def _load_balancer(t: Template) -> tuple[str, dict]:
    ((lid, lb),) = _of_type(t, "AWS::ElasticLoadBalancingV2::LoadBalancer").items()
    return lid, lb["Properties"]


def _client(t: Template) -> dict:
    (client,) = _of_type(t, "AWS::Cognito::UserPoolClient").values()
    return client["Properties"]


def _from_auth(value) -> bool:
    """A cross-stack reference to DbOpsAuth (CDK writes Fn::GetStackOutput or Fn::ImportValue)."""
    text = json.dumps(value)
    return "DbOpsAuth" in text and ("Fn::GetStackOutput" in text or "Fn::ImportValue" in text)


def _sg_ids(t: Template) -> dict[str, str]:
    """service name -> security group logical id (from the ECS service's network configuration)."""
    out = {}
    for name, props in _services(t).items():
        (sg,) = props["NetworkConfiguration"]["AwsvpcConfiguration"]["SecurityGroups"]
        out[name] = sg["Fn::GetAtt"][0]
    return out


def _all_ingress(t: Template) -> list[tuple[str, dict]]:
    """(security group logical id, rule) for inline and standalone ingress rules."""
    rules = []
    for lid, r in _of_type(t, "AWS::EC2::SecurityGroup").items():
        rules += [(lid, rule) for rule in r["Properties"].get("SecurityGroupIngress", [])]
    for r in _of_type(t, "AWS::EC2::SecurityGroupIngress").values():
        p = r["Properties"]
        # a rule on another stack's group (DbOpsData's, via a cross-stack reference) is keyed by that reference
        rules.append((p["GroupId"]["Fn::GetAtt"][0] if "Fn::GetAtt" in p["GroupId"] else json.dumps(p["GroupId"]), p))
    return rules


# --------------------------------------------------------------------------- step 1: no certificate


def test_no_https_and_80_is_503_without_cert(plain):
    t = plain["app"]
    listeners = _listeners(t)
    assert set(listeners) == {80}
    (action,) = listeners[80][1]["DefaultActions"]
    assert action["Type"] == "fixed-response"
    assert action["FixedResponseConfig"] == {"StatusCode": "503", "ContentType": "text/plain",
                                             "MessageBody": "Not ready"}
    # nothing forwards to the app: no frontend target group, no Lambda, the service has no load balancer
    assert not _target_groups(t)
    assert not _of_type(t, "AWS::Lambda::Function")
    assert not _services(t)["frontend"].get("LoadBalancers")  # CDK renders an empty list
    # nothing on 443 is open; port 80 is
    lb_sg = _load_balancer(t)[1]["SecurityGroups"][0]["Fn::GetAtt"][0]
    ports = sorted(rule["FromPort"] for sg, rule in _all_ingress(t) if sg == lb_sg)
    assert ports == [80]
    # the Cognito client keeps its placeholder URLs until the load balancer can serve HTTPS
    assert _client(plain["auth"])["CallbackURLs"] == ["https://localhost/oauth2/idpresponse"]


def test_lb_dns_name_output_for_the_self_signed_step(plain):
    outputs = plain["app"].to_json()["Outputs"]
    lb_lid = _load_balancer(plain["app"])[0]
    assert outputs["LoadBalancerDnsName"]["Value"] == {"Fn::GetAtt": [lb_lid, "DNSName"]}


# --------------------------------------------------------------------------- step 2: certificate


def test_https_authenticate_cognito_with_cert(https):
    t = https["app"]
    listeners = _listeners(t)
    assert set(listeners) == {80, 443}
    props = listeners[443][1]
    assert props["Protocol"] == "HTTPS"
    assert props["Certificates"] == [{"CertificateArn": CERT_ARN}]
    auth, forward = sorted(props["DefaultActions"], key=lambda a: a["Order"])
    assert auth["Type"] == "authenticate-cognito"
    cfg = auth["AuthenticateCognitoConfig"]
    assert int(cfg["SessionTimeout"]) == 43200
    assert cfg["OnUnauthenticatedRequest"] == "authenticate"
    assert cfg["SessionCookieName"] == "AWSELBAuthSessionCookie"
    for key in ("UserPoolArn", "UserPoolClientId", "UserPoolDomain"):
        assert _from_auth(cfg[key]), key
    tg_lid, _ = _frontend_tg(t)
    assert forward["Type"] == "forward"
    assert forward["TargetGroupArn"] == {"Ref": tg_lid}

    # the frontend is the target, still on its pinned revision (ruling R6)
    fe = _services(t)["frontend"]
    assert fe["LoadBalancers"] == [{"ContainerName": "frontend", "ContainerPort": 8501,
                                    "TargetGroupArn": {"Ref": tg_lid}}]
    for name in SERVICES:
        assert _services(t)[name]["TaskDefinition"] == PINNED_ARNS[name], name
    # the frontend accepts 8501 from the load balancer only
    lb_sg = _load_balancer(t)[1]["SecurityGroups"][0]["Fn::GetAtt"][0]
    fe_rules = [rule for sg, rule in _all_ingress(t) if sg == _sg_ids(t)["frontend"]]
    assert len(fe_rules) == 1
    assert fe_rules[0]["FromPort"] == 8501 and fe_rules[0]["SourceSecurityGroupId"]["Fn::GetAtt"][0] == lb_sg

    # Cognito sends the user back to this load balancer
    client = _client(https["auth"])
    assert client["CallbackURLs"] == [f"https://{LB_DNS}/oauth2/idpresponse"]
    assert client["LogoutURLs"] == [f"https://{LB_DNS}/"]


def test_bootstrap_with_cert_keeps_zero_tasks():
    t = _templates(serviceTaskDefinitionArns=None, bootstrap=True, **WITH_CERT)["app"]
    fe = _services(t)["frontend"]
    assert fe["DesiredCount"] == 0 and fe["LoadBalancers"]


def test_cert_without_host_fails():
    with pytest.raises(ValueError, match="lbDnsName"):
        DbOpsContext.from_app(make_app(certificateArn=CERT_ARN))


@pytest.mark.parametrize("arn", [
    "arn:aws:acm:{region}:999999999999:certificate/11111111-2222-3333-4444-555555555555",  # another account
    "arn:aws:acm:ap-south-1:{account}:certificate/11111111-2222-3333-4444-555555555555",  # another region
])
def test_cert_from_another_account_or_region_fails(arn):
    # the load balancer only finds certificates in its own account and region; fail at synth, not in DeployInfra
    arn = arn.format(region=REGION, account=ACCOUNT)
    with pytest.raises(ValueError, match=f"certificateArn: .*not in {ACCOUNT}/{REGION}"):
        DbOpsContext.from_app(make_app(certificateArn=arn, lbDnsName=LB_DNS))


def test_lb_dns_name_is_normalised():
    ctx = DbOpsContext.from_app(make_app(certificateArn=CERT_ARN, lbDnsName=LB_DNS.upper()))
    assert ctx.public_host == LB_DNS
    with pytest.raises(ValueError, match="lbDnsName"):
        DbOpsContext.from_app(make_app(certificateArn=CERT_ARN, lbDnsName="https://x/"))


def test_80_redirects_with_cert(plain, https):
    lid, props = _listeners(https["app"])[80]
    (action,) = props["DefaultActions"]
    assert action["Type"] == "redirect"
    assert action["RedirectConfig"]["Protocol"] == "HTTPS"
    assert action["RedirectConfig"]["Port"] == "443"
    assert action["RedirectConfig"]["StatusCode"] == "HTTP_301"
    # same logical id in both steps, so step 2 updates the port-80 listener instead of adding a second one
    assert lid == _listeners(plain["app"])[80][0]
    # no rule on port 80 forwards anywhere
    for rule in _of_type(https["app"], "AWS::ElasticLoadBalancingV2::ListenerRule").values():
        assert rule["Properties"]["ListenerArn"] == {"Ref": _listeners(https["app"])[443][0]}


def test_stickiness_and_idle_timeout(https):
    _, tg = _frontend_tg(https["app"])
    assert tg["Port"] == 8501 and tg["Protocol"] == "HTTP"
    assert tg["HealthCheckPath"] == "/_stcore/health"
    attrs = _attrs(tg)
    assert attrs["stickiness.enabled"] == "true"
    assert attrs["stickiness.type"] == "lb_cookie"
    _, lb = _load_balancer(https["app"])
    assert _attrs(lb, "LoadBalancerAttributes")["idle_timeout.timeout_seconds"] == "300"


def test_logout_rule_to_lambda(https):
    t = https["app"]
    (rule,) = [r["Properties"] for r in _of_type(t, "AWS::ElasticLoadBalancingV2::ListenerRule").values()]
    assert rule["Conditions"] == [{"Field": "path-pattern", "PathPatternConfig": {"Values": ["/logout"]}}]
    (action,) = rule["Actions"]
    tg_lid, tg = _lambda_tg(t)
    assert action == {"Type": "forward", "TargetGroupArn": {"Ref": tg_lid}}
    assert _attrs(tg)["lambda.multi_value_headers.enabled"] == "true"

    ((fn_lid, fn),) = _of_type(t, "AWS::Lambda::Function").items()
    props = fn["Properties"]
    assert props["Handler"] == "index.handler"
    assert props["Runtime"].startswith("python3.")
    assert "VpcConfig" not in props
    env = props["Environment"]["Variables"]
    assert env["APP_HOST"] == LB_DNS
    assert _from_auth(env["COGNITO_CLIENT_ID"])
    assert "amazoncognito.com" in json.dumps(env["COGNITO_BASE_URL"])
    (target,) = tg["Targets"]
    assert target["Id"] == {"Fn::GetAtt": [fn_lid, "Arn"]}
    perms = [p["Properties"] for p in _of_type(t, "AWS::Lambda::Permission").values()]
    assert any(p["Principal"] == "elasticloadbalancing.amazonaws.com" for p in perms)
    # its log group keeps 30 days like every other one
    log_ref = props["LoggingConfig"]["LogGroup"]["Ref"]
    assert _of_type(t, "AWS::Logs::LogGroup")[log_ref]["Properties"]["RetentionInDays"] == 30
    # bounded: an unauthenticated path must not be able to exhaust the account's Lambda concurrency
    assert props["ReservedConcurrentExecutions"] == 5


def test_logout_reserves_no_concurrency_on_the_free_plan():
    # a new or free-plan account has 10 concurrent executions, all of which must stay unreserved
    t = _templates(**WITH_CERT, freePlan=True)["app"]
    ((_, fn),) = _of_type(t, "AWS::Lambda::Function").items()
    assert "ReservedConcurrentExecutions" not in fn["Properties"]


# --------------------------------------------------------------------------- WAF


def _web_acl(t: Template) -> tuple[str, dict]:
    ((lid, acl),) = _of_type(t, "AWS::WAFv2::WebACL").items()
    return lid, acl["Properties"]


@pytest.mark.parametrize("mode", ["plain", "https"])
def test_waf_rules_and_rate_count_mode(mode, request):
    t = request.getfixturevalue(mode)["app"]
    acl_lid, acl = _web_acl(t)
    assert acl["Scope"] == "REGIONAL"
    assert acl["DefaultAction"] == {"Allow": {}}
    rules = {r["Name"]: r for r in acl["Rules"]}
    managed = {r["Statement"]["ManagedRuleGroupStatement"]["Name"] for r in rules.values()
               if "ManagedRuleGroupStatement" in r["Statement"]}
    assert managed == {"AWSManagedRulesCommonRuleSet", "AWSManagedRulesKnownBadInputsRuleSet",
                       "AWSManagedRulesAmazonIpReputationList"}
    for r in rules.values():
        if "ManagedRuleGroupStatement" in r["Statement"]:
            assert r["Statement"]["ManagedRuleGroupStatement"]["VendorName"] == "AWS"
            assert r["OverrideAction"] == {"None": {}}
    (rate,) = [r for r in rules.values() if "RateBasedStatement" in r["Statement"]]
    stmt = rate["Statement"]["RateBasedStatement"]
    assert stmt["Limit"] == 2000 and stmt["AggregateKeyType"] == "IP"
    assert stmt.get("EvaluationWindowSec", 300) == 300
    assert rate["Action"] == {"Count": {}}
    assert len({r["Priority"] for r in rules.values()}) == len(rules)
    # associated with the load balancer
    (assoc,) = [r["Properties"] for r in _of_type(t, "AWS::WAFv2::WebACLAssociation").values()]
    assert assoc["WebACLArn"] == {"Fn::GetAtt": [acl_lid, "Arn"]}
    assert assoc["ResourceArn"] == {"Ref": _load_balancer(t)[0]}


@pytest.mark.parametrize("mode", ["plain", "https"])
def test_waf_common_rule_set_counts_size_rules_that_trip_sign_in(mode, request):
    """The ALB's /oauth2/idpresponse query string and its sharded session cookies can exceed the CommonRuleSet size
    limits; those two rules count, the rest of the group still blocks (final review item 1)."""
    _, acl = _web_acl(request.getfixturevalue(mode)["app"])
    (common,) = [r for r in acl["Rules"] if r["Statement"].get("ManagedRuleGroupStatement", {}).get("Name")
                 == "AWSManagedRulesCommonRuleSet"]
    stmt = common["Statement"]["ManagedRuleGroupStatement"]
    overrides = {o["Name"]: o["ActionToUse"] for o in stmt["RuleActionOverrides"]}
    assert overrides == {"SizeRestrictions_QUERYSTRING": {"Count": {}},
                         "SizeRestrictions_Cookie_HEADER": {"Count": {}}}
    assert common["OverrideAction"] == {"None": {}}  # the group itself still blocks
    for r in acl["Rules"]:
        other = r["Statement"].get("ManagedRuleGroupStatement")
        if other and other["Name"] != "AWSManagedRulesCommonRuleSet":
            assert "RuleActionOverrides" not in other


@pytest.mark.parametrize("value", [True, "true"])
def test_waf_rate_block_when_context_true(value):
    _, acl = _web_acl(_templates(wafRateBlock=value)["app"])
    (rate,) = [r for r in acl["Rules"] if "RateBasedStatement" in r["Statement"]]
    assert rate["Action"] == {"Block": {}}


# --------------------------------------------------------------------------- the domain


def test_domain_creates_certificate_and_alias(domain):
    t = domain["app"]
    ((cert_lid, cert),) = _of_type(t, "AWS::CertificateManager::Certificate").items()
    assert cert["Properties"]["DomainName"] == DOMAIN
    assert cert["Properties"]["ValidationMethod"] == "DNS"
    assert cert["Properties"]["DomainValidationOptions"] == [{"DomainName": DOMAIN, "HostedZoneId": ZONE}]
    assert _listeners(t)[443][1]["Certificates"] == [{"CertificateArn": {"Ref": cert_lid}}]
    ((_, record),) = _of_type(t, "AWS::Route53::RecordSet").items()
    rp = record["Properties"]
    assert rp["Name"] == f"{DOMAIN}." and rp["Type"] == "A" and rp["HostedZoneId"] == ZONE
    lb_lid = _load_balancer(t)[0]
    assert rp["AliasTarget"]["DNSName"]["Fn::Join"][1][1] == {"Fn::GetAtt": [lb_lid, "DNSName"]}
    assert _of_type(t, "AWS::Lambda::Function")  # /logout is there too
    fn = next(iter(_of_type(t, "AWS::Lambda::Function").values()))
    assert fn["Properties"]["Environment"]["Variables"]["APP_HOST"] == DOMAIN
    client = _client(domain["auth"])
    assert client["CallbackURLs"] == [f"https://{DOMAIN}/oauth2/idpresponse"]
    assert client["LogoutURLs"] == [f"https://{DOMAIN}/"]


def test_domain_without_zone_validates_by_hand():
    t = _templates(domainName=DOMAIN)["app"]
    (cert,) = _of_type(t, "AWS::CertificateManager::Certificate").values()
    assert cert["Properties"]["ValidationMethod"] == "DNS"
    assert "HostedZoneId" not in json.dumps(cert["Properties"])
    assert not _of_type(t, "AWS::Route53::RecordSet")


def test_domain_wins_over_self_signed_certificate():
    t = _templates(domainName=DOMAIN, **WITH_CERT)
    ((cert_lid, _),) = _of_type(t["app"], "AWS::CertificateManager::Certificate").items()
    assert _listeners(t["app"])[443][1]["Certificates"] == [{"CertificateArn": {"Ref": cert_lid}}]
    assert _client(t["auth"])["CallbackURLs"] == [f"https://{DOMAIN}/oauth2/idpresponse"]


def test_main_synthesizes_without_a_cycle():
    """DbOpsApp references DbOpsAuth; the callback URL comes from context, so DbOpsAuth never references DbOpsApp."""
    for overrides in ({}, WITH_CERT, {"domainName": DOMAIN, "hostedZoneId": ZONE}):
        assembly = main(["--skip-network-checks"], app=make_app(**overrides))
        auth = assembly.get_stack_by_name("DbOpsAuth")
        assert "DbOpsApp" not in {d.id for d in auth.dependencies}, overrides
        assert "DbOpsApp" not in json.dumps(auth.template), overrides
        assert "DbOpsAuth" in {d.id for d in assembly.get_stack_by_name("DbOpsApp").dependencies}


# --------------------------------------------------------------------------- exposure


@pytest.mark.parametrize("mode", ["plain", "https"])
def test_only_alb_public(mode, request):
    t = request.getfixturevalue(mode)["app"]
    _, lb = _load_balancer(t)
    assert lb["Scheme"] == "internet-facing"
    assert lb["Type"] == "application"
    assert sorted(lb["Subnets"]) == sorted(PUBLIC)
    lb_sg = lb["SecurityGroups"][0]["Fn::GetAtt"][0]
    for name, props in _services(t).items():
        net = props["NetworkConfiguration"]["AwsvpcConfiguration"]
        assert net["AssignPublicIp"] == "DISABLED", name
        assert sorted(net["Subnets"]) == sorted(APP), name
    for fn in _of_type(t, "AWS::Lambda::Function").values():
        assert "VpcConfig" not in fn["Properties"]
    # the only rules open to an address range belong to the load balancer
    cidr_rules = [(sg, rule) for sg, rule in _all_ingress(t) if "CidrIp" in rule or "CidrIpv6" in rule]
    assert cidr_rules
    for sg, rule in cidr_rules:
        assert sg == lb_sg, (sg, rule)
    # no other stack opens anything to an address range
    for name in ("ecr", "data", "auth"):
        assert not [r for _, r in _all_ingress(request.getfixturevalue(mode)[name]) if "CidrIp" in r], name


# --------------------------------------------------------------------------- alarms


@pytest.mark.parametrize("mode", ["plain", "https"])
def test_alarm_names_prefix_dbopsapp(mode, request):
    t = request.getfixturevalue(mode)["app"]
    ((topic_lid, topic),) = _of_type(t, "AWS::SNS::Topic").items()
    assert topic["Properties"]["TopicName"] == "dbops-ops-alerts"
    alarms = {r["Properties"]["AlarmName"]: r["Properties"] for r in _of_type(t, "AWS::CloudWatch::Alarm").values()}
    expected = {f"dbopsapp-{s}-running-below-desired" for s in SERVICES} | {"dbopsapp-rds-cpu",
                                                                             "dbopsapp-rds-free-storage"}
    if mode == "https":  # the load-balancer alarms watch the app's target group and traffic
        expected |= {"dbopsapp-unhealthy-targets", "dbopsapp-alb-5xx"}
    assert set(alarms) == expected
    for name, props in alarms.items():
        assert props["AlarmActions"] == [{"Ref": topic_lid}], name
        assert props["OKActions"] == [{"Ref": topic_lid}], name


def test_alarm_thresholds(https):
    alarms = {r["Properties"]["AlarmName"]: r["Properties"]
              for r in _of_type(https["app"], "AWS::CloudWatch::Alarm").values()}
    cpu = alarms["dbopsapp-rds-cpu"]
    assert cpu["MetricName"] == "CPUUtilization" and cpu["Namespace"] == "AWS/RDS" and cpu["Threshold"] == 80
    storage = alarms["dbopsapp-rds-free-storage"]
    assert storage["MetricName"] == "FreeStorageSpace" and storage["ComparisonOperator"] == "LessThanThreshold"
    assert storage["Threshold"] == 0.2 * 20 * 1024**3  # 20% of the allocated 20 GiB
    five = alarms["dbopsapp-alb-5xx"]
    (expr,) = [m for m in five["Metrics"] if m.get("ReturnData", True)]
    assert "RequestCount" in json.dumps(five["Metrics"]) and "5XX" in json.dumps(five["Metrics"])
    assert expr["Expression"] and five["Threshold"] == 5
    assert all(m.get("MetricStat", {}).get("Period", 300) == 300 for m in five["Metrics"])
    unhealthy = alarms["dbopsapp-unhealthy-targets"]
    assert unhealthy["MetricName"] == "UnHealthyHostCount"
    assert unhealthy["ComparisonOperator"] == "GreaterThanOrEqualToThreshold" and unhealthy["Threshold"] == 1
    below = alarms["dbopsapp-executor-running-below-desired"]
    assert "RunningTaskCount" in json.dumps(below["Metrics"]) and "DesiredTaskCount" in json.dumps(below["Metrics"])
    # at 0 running tasks Container Insights emits no RunningTaskCount datapoint: fill it with 0 so the alarm fires
    for service in SERVICES:
        metrics = alarms[f"dbopsapp-{service}-running-below-desired"]["Metrics"]
        (expr,) = [m for m in metrics if "Expression" in m]
        ids = {m["MetricStat"]["Metric"]["MetricName"]: m["Id"] for m in metrics if "MetricStat" in m}
        assert expr["Expression"] == f"{ids['DesiredTaskCount']} - FILL({ids['RunningTaskCount']}, 0)", service
    # the running-task metrics come from Container Insights
    (cluster,) = _of_type(https["app"], "AWS::ECS::Cluster").values()
    settings = {s["Name"]: s["Value"] for s in cluster["Properties"]["ClusterSettings"]}
    assert settings["containerInsights"] == "enabled"


# --------------------------------------------------------------------------- scripts/self-signed-cert.sh


def _fake_bin(tmp_path: Path) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    fake_openssl = f"""#!/usr/bin/env bash
echo "openssl $*" >> {log}
while [ $# -gt 0 ]; do
  case "$1" in
    -keyout) echo "KEY" > "$2"; shift ;;
    -out) echo "CERT" > "$2"; shift ;;
  esac
  shift
done
"""
    fake_aws = f"""#!/usr/bin/env bash
echo "aws $*" >> {log}
echo "arn:aws:acm:{REGION}:{ACCOUNT}:certificate/abcd"
"""
    for name, body in (("openssl", fake_openssl), ("aws", fake_aws)):
        path = bindir / name
        path.write_text(body)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return bindir


def test_self_signed_script_syntax(tmp_path):
    assert SCRIPT.exists()
    assert os.access(SCRIPT, os.X_OK)
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
    assert "set -euo pipefail" in SCRIPT.read_text()

    usage = subprocess.run(["bash", str(SCRIPT)], check=False, capture_output=True, text=True)
    assert usage.returncode == 2 and "usage" in usage.stderr.lower()

    env = {**os.environ, "PATH": f"{_fake_bin(tmp_path)}:{os.environ['PATH']}"}
    run = subprocess.run(["bash", str(SCRIPT), LB_DNS.upper()], check=False, capture_output=True, text=True, env=env)
    assert run.returncode == 0, run.stderr
    assert run.stdout == f"arn:aws:acm:{REGION}:{ACCOUNT}:certificate/abcd\n"  # the ARN alone, for $(...)
    assert f"lbDnsName={LB_DNS}" in run.stderr  # the next step, with the name lower-cased
    calls = (tmp_path / "calls.log").read_text()
    assert f"/CN={LB_DNS}" in calls and f"subjectAltName=DNS:{LB_DNS}" in calls
    assert "aws acm import-certificate" in calls and "--private-key fileb://" in calls


def test_self_signed_script_rejects_a_url():
    run = subprocess.run(["bash", str(SCRIPT), "https://x.example.com/"], check=False, capture_output=True, text=True)
    assert run.returncode == 2


def test_frontend_stays_pinned_across_image_tags_with_cert():
    """Ruling R6 with the load balancer attached: a new imageTag changes nothing in any service resource."""
    before = _services(_templates(imageTag="aaa111", **WITH_CERT)["app"])
    after = _services(_templates(imageTag="bbb222", **WITH_CERT)["app"])
    assert before == after
    assert before["frontend"]["TaskDefinition"] == PINNED_ARNS["frontend"]
