"""Locally minted Entra-shaped tokens and key documents. No network, no real keys."""

import json
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from spa.adapters.entra import EntraConfig, EntraVerifier, issuer, jwks_url

API = "a0000000-0000-4000-8000-0000000000a1"
WEB = "a0000000-0000-4000-8000-0000000000b2"
DIRECTORY = UUID("10000000-0000-4000-8000-000000000001")
OTHER_DIRECTORY = UUID("10000000-0000-4000-8000-000000000002")
SUBJECT = UUID("20000000-0000-4000-8000-000000000001")
SID = "00aa11bb-22cc-33dd-44ee-55ff66778899"


def new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def public_jwk(key: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    return {**jwk, "kid": kid, "use": "sig"}


@dataclass
class Issuer:
    """A fake identity provider: signing keys per directory and a fetch counter."""

    keys: dict[UUID, dict[str, rsa.RSAPrivateKey]] = field(default_factory=dict)
    fetches: list[str] = field(default_factory=list)
    fail: bool = False

    def add_key(self, tid: UUID = DIRECTORY, kid: str = "k1") -> rsa.RSAPrivateKey:
        key = new_key()
        self.keys.setdefault(tid, {})[kid] = key
        return key

    async def fetch(self, url: str) -> bytes:
        self.fetches.append(url)
        if self.fail:
            raise ConnectionError("offline")
        for tid, keys in self.keys.items():
            if url == jwks_url(tid):
                body = {"keys": [public_jwk(k, kid) for kid, k in keys.items()]}
                return json.dumps(body).encode()
        raise ConnectionError("unknown url")

    def sign(
        self,
        claims: dict[str, Any],
        *,
        tid: UUID = DIRECTORY,
        kid: str = "k1",
        headers: dict[str, Any] | None = None,
        key: rsa.RSAPrivateKey | None = None,
    ) -> str:
        signer = key if key is not None else self.keys[tid][kid]
        return jwt.encode(
            claims, signer, algorithm="RS256", headers={"kid": kid, **(headers or {})}
        )


def access_claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": issuer(DIRECTORY),
        "aud": API,
        "exp": now + 3600,
        "nbf": now - 10,
        "iat": now - 10,
        "ver": "2.0",
        "tid": str(DIRECTORY),
        "oid": str(SUBJECT),
        "sid": SID,
        "scp": "access_as_user",
        "azp": WEB,
        "auth_time": now - 10,
    }
    claims.update(overrides)
    return {k: v for k, v in claims.items() if v is not None}


def id_claims(nonce: str, auth_time: int | None = None, **overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": issuer(DIRECTORY),
        "aud": WEB,
        "exp": now + 3600,
        "nbf": now - 10,
        "iat": now - 10,
        "ver": "2.0",
        "tid": str(DIRECTORY),
        "oid": str(SUBJECT),
        "sid": SID,
        "nonce": nonce,
        "auth_time": now - 5 if auth_time is None else auth_time,
    }
    claims.update(overrides)
    return {k: v for k, v in claims.items() if v is not None}


def config(*tenants: UUID) -> EntraConfig:
    return EntraConfig(
        api_client_id=API, spa_client_id=WEB, tenants=frozenset(tenants or {DIRECTORY})
    )


def verifier(provider: Issuer, *tenants: UUID, **kwargs: Any) -> EntraVerifier:
    return EntraVerifier(config(*tenants), provider.fetch, **kwargs)
