"""Task-role policies (deployment design §5.3). ``services/<service>/iam-policy.json`` stays the single source: it is
loaded at synth time, with ``HOME_REGION`` and ``ACCOUNT_ID`` substituted (health-analytics' SNS topic ARN)."""

from __future__ import annotations

import json
from pathlib import Path

from aws_cdk import aws_iam as iam

from .context import DbOpsContext

REPO_ROOT = Path(__file__).resolve().parents[2]

POLICY_FILES = {
    "agent-api": REPO_ROOT / "services" / "agent_api" / "iam-policy.json",
    "executor": REPO_ROOT / "services" / "executor" / "iam-policy.json",
    "health-analytics": REPO_ROOT / "services" / "health_analytics" / "iam-policy.json",
}

# Login design §5.5 / Global Constraints: exactly these, on the user pool ARN only, for the executor only.
COGNITO_ADMIN_ACTIONS = (
    "AdminCreateUser",
    "AdminAddUserToGroup",
    "AdminRemoveUserFromGroup",
    "AdminUserGlobalSignOut",
    "AdminDisableUser",
    "AdminEnableUser",
    "AdminResetUserPassword",
    "AdminDeleteSoftwareToken",
    "ListUsers",
    "ListUsersInGroup",
    "AdminGetUser",
    "AdminListGroupsForUser",
)


def policy_document(service: str, ctx: DbOpsContext) -> iam.PolicyDocument:
    """The service's ``iam-policy.json`` as a PolicyDocument, placeholders substituted."""
    text = POLICY_FILES[service].read_text()
    text = text.replace("HOME_REGION", ctx.region).replace("ACCOUNT_ID", ctx.account)
    return iam.PolicyDocument.from_json(json.loads(text))


def cognito_admin_document(user_pool_arn: str) -> iam.PolicyDocument:
    return iam.PolicyDocument(
        statements=[
            iam.PolicyStatement(
                sid="ManageDbOpsUsers",
                actions=[f"cognito-idp:{a}" for a in COGNITO_ADMIN_ACTIONS],
                resources=[user_pool_arn],
            )
        ]
    )
