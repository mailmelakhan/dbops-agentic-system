"""The internet-facing edge of DbOpsApp (deployment design §5.4): the load balancer, Cognito sign-in, ``/logout``,
WAF and, with ``domainName``, the certificate and the alias record.

Two steps before the domain exists, chosen by context:

- **No certificate** (step 1): port 80 answers a fixed ``503 Not ready``; there is no 443 listener and nothing
  forwards to the app (the frontend service isn't attached to a target group).
- **``certificateArn`` + ``lbDnsName``** (step 2, self-signed) or **``domainName``**: port 80 redirects to 443; 443
  runs ``authenticate-cognito`` (12 h session) and then forwards to the frontend; ``/logout`` goes to a Lambda.

The port-80 listener keeps one construct ID in both steps, so step 2 updates it in place (a second listener on 80
would fail). Attaching the frontend changes only the service's ``LoadBalancers``; its ``TaskDefinition`` stays the
pinned revision (ruling R6, app_stack.py).
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_elasticloadbalancingv2_actions as elbv2_actions
from aws_cdk import aws_route53 as route53
from aws_cdk import aws_route53_targets as route53_targets
from aws_cdk import aws_wafv2 as wafv2
from constructs import Construct

from .auth_stack import DbOpsAuth
from .context import DbOpsContext
from .logout_lambda import LogoutFunction
from .network import Network
from .services import FRONTEND

LOAD_BALANCER_NAME = "dbops"
IDLE_TIMEOUT = cdk.Duration.seconds(300)  # Streamlit's WebSocket
SESSION_TIMEOUT = cdk.Duration.hours(12)
SESSION_COOKIE = "AWSELBAuthSessionCookie"  # the default, named here because the logout Lambda expires it
LOGOUT_RULE_PRIORITY = 10
WAF_RATE_LIMIT = 2000  # requests per IP per 5 minutes
WAF_MANAGED_RULE_GROUPS = (
    "AWSManagedRulesCommonRuleSet",
    "AWSManagedRulesKnownBadInputsRuleSet",
    "AWSManagedRulesAmazonIpReputationList",
)
# The ALB's /oauth2/idpresponse callback (a long ``state``) and its sharded AWSELBAuthSessionCookie-* cookies can
# exceed these CommonRuleSet size limits and 403 every sign-in, so they only count; the rest of the group blocks.
WAF_COUNT_ONLY_RULES = {
    "AWSManagedRulesCommonRuleSet": ("SizeRestrictions_QUERYSTRING", "SizeRestrictions_Cookie_HEADER"),
}


class Edge(Construct):
    """Exposes ``load_balancer``, ``frontend_target_group`` and ``logout`` (both None in step 1) and ``web_acl``."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        ctx: DbOpsContext,
        network: Network,
        auth: DbOpsAuth,
        frontend: ecs.FargateService,
    ) -> None:
        super().__init__(scope, construct_id)
        self.load_balancer = elbv2.ApplicationLoadBalancer(
            self,
            "LoadBalancer",
            load_balancer_name=LOAD_BALANCER_NAME,
            vpc=network.vpc,
            internet_facing=True,
            vpc_subnets=ec2.SubnetSelection(subnets=network.public_subnets),
            idle_timeout=IDLE_TIMEOUT,
            drop_invalid_header_fields=True,
        )
        self.frontend_target_group: elbv2.ApplicationTargetGroup | None = None
        self.logout: LogoutFunction | None = None

        certificate = self._certificate(ctx)
        self.load_balancer.add_listener(
            "Http",
            port=80,
            protocol=elbv2.ApplicationProtocol.HTTP,
            open=True,
            default_action=(
                elbv2.ListenerAction.redirect(protocol="HTTPS", port="443", permanent=True)
                if certificate
                else elbv2.ListenerAction.fixed_response(503, content_type="text/plain", message_body="Not ready")
            ),
        )
        if certificate:
            self._https(certificate, ctx, network, auth, frontend)
        self.web_acl = self._waf(ctx)

    # -------------------------------------------------------------------- certificate and domain

    def _certificate(self, ctx: DbOpsContext) -> elbv2.IListenerCertificate | None:
        if ctx.domain_name:
            zone = (
                route53.HostedZone.from_hosted_zone_attributes(
                    self, "Zone", hosted_zone_id=ctx.hosted_zone_id, zone_name=ctx.domain_name
                )
                if ctx.hosted_zone_id
                else None
            )
            # Without a zone, CloudFormation waits until the validation CNAME (shown in the ACM console and the
            # stack events) is added by hand.
            cert = acm.Certificate(
                self,
                "Certificate",
                domain_name=ctx.domain_name,
                validation=acm.CertificateValidation.from_dns(zone),
            )
            if zone:
                route53.ARecord(
                    self,
                    "Alias",
                    zone=zone,
                    record_name=f"{ctx.domain_name}.",
                    target=route53.RecordTarget.from_alias(route53_targets.LoadBalancerTarget(self.load_balancer)),
                )
            return elbv2.ListenerCertificate.from_certificate_manager(cert)
        if ctx.certificate_arn:
            return elbv2.ListenerCertificate.from_arn(ctx.certificate_arn)
        return None

    # -------------------------------------------------------------------- HTTPS, sign-in, logout

    def _https(
        self,
        certificate: elbv2.IListenerCertificate,
        ctx: DbOpsContext,
        network: Network,
        auth: DbOpsAuth,
        frontend: ecs.FargateService,
    ) -> None:
        self.frontend_target_group = elbv2.ApplicationTargetGroup(
            self,
            "FrontendTargetGroup",
            vpc=network.vpc,
            port=FRONTEND.port,
            protocol=elbv2.ApplicationProtocol.HTTP,
            target_type=elbv2.TargetType.IP,
            health_check=elbv2.HealthCheck(path=FRONTEND.health_path, healthy_http_codes="200"),
            # Streamlit keeps a session in one task; the cookie lasts as long as the sign-in session.
            stickiness_cookie_duration=SESSION_TIMEOUT,
            targets=[frontend.load_balancer_target(container_name=FRONTEND.name, container_port=FRONTEND.port)],
        )
        listener = self.load_balancer.add_listener(
            "Https",
            port=443,
            protocol=elbv2.ApplicationProtocol.HTTPS,
            certificates=[certificate],
            ssl_policy=elbv2.SslPolicy.RECOMMENDED_TLS,
            open=True,
            default_action=elbv2_actions.AuthenticateCognitoAction(
                user_pool=auth.pool,
                user_pool_client=auth.client,
                user_pool_domain=auth.domain,
                scope="openid email profile",
                session_cookie_name=SESSION_COOKIE,
                session_timeout=SESSION_TIMEOUT,
                on_unauthenticated_request=elbv2.UnauthenticatedAction.AUTHENTICATE,
                next=elbv2.ListenerAction.forward([self.frontend_target_group]),
            ),
        )
        self.logout = LogoutFunction(self, "Logout", auth=auth, host=ctx.public_host,
                                     reserve_concurrency=not ctx.free_plan)
        listener.add_action(
            "Logout",
            priority=LOGOUT_RULE_PRIORITY,
            conditions=[elbv2.ListenerCondition.path_patterns(["/logout"])],
            action=elbv2.ListenerAction.forward([self.logout.target_group]),
        )

    # -------------------------------------------------------------------- WAF

    def _waf(self, ctx: DbOpsContext) -> wafv2.CfnWebACL:
        def visibility(name: str) -> wafv2.CfnWebACL.VisibilityConfigProperty:
            return wafv2.CfnWebACL.VisibilityConfigProperty(
                cloud_watch_metrics_enabled=True, metric_name=name, sampled_requests_enabled=True
            )

        # Count first (two weeks of real traffic), then block with -c wafRateBlock=true (deployment design §5.4).
        rate_action = (
            wafv2.CfnWebACL.RuleActionProperty(block={})
            if ctx.waf_rate_block
            else wafv2.CfnWebACL.RuleActionProperty(count={})
        )
        rules = [
            wafv2.CfnWebACL.RuleProperty(
                name="RateLimitPerIp",
                priority=0,
                statement=wafv2.CfnWebACL.StatementProperty(
                    rate_based_statement=wafv2.CfnWebACL.RateBasedStatementProperty(
                        limit=WAF_RATE_LIMIT, aggregate_key_type="IP", evaluation_window_sec=300
                    )
                ),
                action=rate_action,
                visibility_config=visibility("dbops-rate-limit"),
            ),
            *(
                wafv2.CfnWebACL.RuleProperty(
                    name=group,
                    priority=i,
                    statement=wafv2.CfnWebACL.StatementProperty(
                        managed_rule_group_statement=wafv2.CfnWebACL.ManagedRuleGroupStatementProperty(
                            vendor_name="AWS",
                            name=group,
                            rule_action_overrides=[
                                wafv2.CfnWebACL.RuleActionOverrideProperty(
                                    name=rule, action_to_use=wafv2.CfnWebACL.RuleActionProperty(count={})
                                )
                                for rule in WAF_COUNT_ONLY_RULES[group]
                            ]
                            if group in WAF_COUNT_ONLY_RULES
                            else None,
                        )
                    ),
                    override_action=wafv2.CfnWebACL.OverrideActionProperty(none={}),
                    visibility_config=visibility(f"dbops-{group}"),
                )
                for i, group in enumerate(WAF_MANAGED_RULE_GROUPS, start=1)
            ),
        ]
        acl = wafv2.CfnWebACL(
            self,
            "WebAcl",
            name="dbops",
            scope="REGIONAL",
            default_action=wafv2.CfnWebACL.DefaultActionProperty(allow={}),
            rules=rules,
            visibility_config=visibility("dbops"),
        )
        wafv2.CfnWebACLAssociation(
            self, "WebAclAssociation", resource_arn=self.load_balancer.load_balancer_arn, web_acl_arn=acl.attr_arn
        )
        return acl
