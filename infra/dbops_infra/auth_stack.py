"""DbOpsAuth: the Cognito user pool, its app client, the three role groups and a Cognito-hosted domain
(login design §5.2, deployment design §5.1).

The callback and logout URLs point at the host users sign in on, ``ctx.public_host``: ``domainName``, or in the
self-signed step the load balancer's DNS name from the context value ``lbDnsName``. They come from context, not from
the load balancer resource, because DbOpsApp already references this stack and the reverse reference would be a
cycle. Before the load balancer can serve HTTPS (step 1), they are ``https://localhost`` placeholders.
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_cognito as cognito
from constructs import Construct

from .context import DbOpsContext

ROLE_GROUPS = ("READ", "SAFE-WRITE", "PRIVILEGED")
TOKEN_VALIDITY = cdk.Duration.hours(12)
# Until the load balancer serves HTTPS; never a third party's host (CDK's default is https://example.com).
PLACEHOLDER_CALLBACK = "https://localhost/oauth2/idpresponse"
PLACEHOLDER_LOGOUT = "https://localhost/"


def domain_prefix(ctx: DbOpsContext) -> str:
    """Cognito domain prefixes are unique per region across all accounts, so the account ID keeps it ours."""
    return f"dbops-{ctx.account}"


class DbOpsAuth(cdk.Stack):
    """Exposes ``pool``, ``client``, ``cfn_client`` (the L1 for overrides) and ``domain``."""

    def __init__(self, scope: Construct, construct_id: str = "DbOpsAuth", *, ctx: DbOpsContext, **kwargs) -> None:
        super().__init__(scope, construct_id, env=ctx.env, **kwargs)
        self.ctx = ctx

        self.pool = cognito.UserPool(
            self,
            "UserPool",
            user_pool_name="dbops",
            self_sign_up_enabled=False,
            sign_in_aliases=cognito.SignInAliases(username=True),
            sign_in_case_sensitive=False,
            standard_attributes=cognito.StandardAttributes(
                email=cognito.StandardAttribute(required=True, mutable=True),
            ),
            auto_verify=cognito.AutoVerifiedAttrs(email=True),
            mfa=cognito.Mfa.REQUIRED,
            mfa_second_factor=cognito.MfaSecondFactor(otp=True, sms=False),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            password_policy=cognito.PasswordPolicy(
                min_length=12,
                require_lowercase=True,
                require_uppercase=True,
                require_digits=True,
                require_symbols=True,
            ),
            deletion_protection=True,
            removal_policy=cdk.RemovalPolicy.RETAIN,
        )

        if ctx.public_host:
            callbacks = [f"https://{ctx.public_host}/oauth2/idpresponse"]
            logouts = [f"https://{ctx.public_host}/"]
        else:
            callbacks, logouts = [PLACEHOLDER_CALLBACK], [PLACEHOLDER_LOGOUT]

        twelve_h = TOKEN_VALIDITY
        self.client = self.pool.add_client(
            "AppClient",
            user_pool_client_name="dbops-alb",
            generate_secret=True,  # the load balancer's authenticate-cognito action needs one
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL, cognito.OAuthScope.PROFILE],
                callback_urls=callbacks,
                logout_urls=logouts,
            ),
            supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
            access_token_validity=twelve_h,
            id_token_validity=twelve_h,
            refresh_token_validity=twelve_h,
            prevent_user_existence_errors=True,
            enable_token_revocation=True,
        )
        self.cfn_client: cognito.CfnUserPoolClient = self.client.node.default_child
        # The load balancer only uses the hosted-UI code flow and refresh; no SRP, custom or password auth.
        self.cfn_client.add_property_override("ExplicitAuthFlows", ["ALLOW_REFRESH_TOKEN_AUTH"])

        for group in ROLE_GROUPS:
            cognito.CfnUserPoolGroup(
                self,
                f"Group{group.title().replace('-', '')}",
                user_pool_id=self.pool.user_pool_id,
                group_name=group,
                description=f"DB Ops role {group}; a user belongs to exactly one role group",
            )

        self.domain = self.pool.add_domain(
            "Domain",
            cognito_domain=cognito.CognitoDomainOptions(domain_prefix=domain_prefix(ctx)),
            # The classic hosted UI needs no branding resource; it runs first sign-in (new password, TOTP setup).
            managed_login_version=cognito.ManagedLoginVersion.CLASSIC_HOSTED_UI,
        )

    def set_oauth_urls(self, *, callback_urls: list[str], logout_urls: list[str]) -> None:
        """Override the callback and logout URLs (unused by the app, which derives them from ``ctx.public_host``)."""
        self.cfn_client.add_property_override("CallbackURLs", callback_urls)
        self.cfn_client.add_property_override("LogoutURLs", logout_urls)
