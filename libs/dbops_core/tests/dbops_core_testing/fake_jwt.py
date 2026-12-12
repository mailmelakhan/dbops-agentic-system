"""A fake Cognito issuer: signs RS256 access tokens and serves the matching JWKS. No AWS involved."""

import json
import time
import uuid

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm


class FakeIssuer:
    def __init__(self, pool_id: str = "eu-west-1_TESTPOOL", client_id: str = "test-client", region: str = "eu-west-1"):
        self.pool_id = pool_id
        self.client_id = client_id
        self.region = region
        self.issuer = f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"
        self.kid = "test-kid-1"
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def token(self, username: str, groups: list[str], *, iat: int | None = None, exp_in: int = 3600,
              token_use: str = "access", client_id: str | None = None, kid: str | None = None,
              issuer: str | None = None, key=None) -> str:
        now = int(time.time()) if iat is None else int(iat)
        claims = {
            "sub": str(uuid.uuid4()),
            "iss": issuer or self.issuer,
            "client_id": client_id or self.client_id,
            "token_use": token_use,
            "scope": "openid email profile",
            "auth_time": now,
            "iat": now,
            "exp": now + exp_in,
            "jti": str(uuid.uuid4()),
            "username": username,
        }
        if groups:
            claims["cognito:groups"] = list(groups)
        return jwt.encode(claims, key or self._key, algorithm="RS256", headers={"kid": kid or self.kid})

    def jwks(self) -> dict:
        jwk = json.loads(RSAAlgorithm.to_jwk(self._key.public_key()))
        jwk.update({"kid": self.kid, "alg": "RS256", "use": "sig"})
        return {"keys": [jwk]}
