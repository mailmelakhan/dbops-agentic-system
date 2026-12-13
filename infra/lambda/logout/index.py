"""GET /logout behind the DB Ops load balancer (login design §5.2).

Ends both sessions: expires the load balancer's session cookie shards (``AWSELBAuthSessionCookie-0`` ... ``-3``) and
redirects to Cognito's ``/logout``, which ends the Cognito session and sends the browser back to the app, where the
load balancer signs the user in afresh.

The target group has ``lambda.multi_value_headers.enabled=true``; that is what lets four ``Set-Cookie`` headers
through (a single-value ``headers`` map holds one value per name). The ``logout_uri`` comes from configuration and
must match the app client's registered logout URL; the request's Host header is never used.

Environment: ``COGNITO_BASE_URL`` (``https://<prefix>.auth.<region>.amazoncognito.com``), ``COGNITO_CLIENT_ID`` and
``APP_HOST`` (the host users sign in on).
"""

from __future__ import annotations

import os
from urllib.parse import urlencode

SESSION_COOKIE = "AWSELBAuthSessionCookie"
COOKIE_SHARDS = 4  # the load balancer splits a large session cookie into up to 4 shards


def handler(event, context):
    base_url = os.environ["COGNITO_BASE_URL"].rstrip("/")
    query = urlencode({"client_id": os.environ["COGNITO_CLIENT_ID"], "logout_uri": f"https://{os.environ['APP_HOST']}/"})
    return {
        "statusCode": 302,
        "statusDescription": "302 Found",
        "isBase64Encoded": False,
        "multiValueHeaders": {
            "Location": [f"{base_url}/logout?{query}"],
            "Set-Cookie": [
                f"{SESSION_COOKIE}-{i}=; Max-Age=-1; Path=/; Secure; HttpOnly" for i in range(COOKIE_SHARDS)
            ],
            "Cache-Control": ["no-store"],
        },
        "body": "",
    }
