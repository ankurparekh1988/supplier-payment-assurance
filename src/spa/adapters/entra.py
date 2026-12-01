"""Microsoft Entra token verification: delegated v2 access tokens and step-up ID tokens.

The only module that touches JWT or JWKS code. Authorities are built from the
configured tenant allow-list; a URL in a token header (``jku``, ``x5u``) is never
fetched and embedded keys (``jwk``, ``x5c``) are never used. Every claim we rely on is
required explicitly, because PyJWT otherwise validates only the claims present.

Signing keys are cached per tenant for an hour. An unknown ``kid`` triggers at most one
refresh per tenant every five minutes, single-flight; a fetch that fails denies the
request as unavailable (503), never as an invalid signature.
"""

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import jwt

from spa.app.errors import InvalidTokenError, KeysUnavailableError
from spa.app.identity import AccessClaims, IdClaims

MAX_TOKEN_BYTES = 16 * 1024
LEEWAY_SECONDS = 60
KEY_TTL_SECONDS = 3600.0
REFRESH_INTERVAL_SECONDS = 300.0
FAILED_FETCH_BACKOFF_SECONDS = 5.0
FETCH_BUDGET_SECONDS = 2.0
MAX_JWKS_BYTES = 64 * 1024
MAX_KEYS = 20
SCOPE = "access_as_user"

_SID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_COMMON = ("iss", "aud", "exp", "nbf", "iat", "ver", "tid", "oid", "sid")
# auth_time is required on access tokens (R21-Q2) as the replay floor's sign-in marker.
ACCESS_REQUIRED = (*_COMMON, "scp", "azp", "auth_time")
ID_REQUIRED = (*_COMMON, "nonce", "auth_time")

Fetch = Callable[[str], Awaitable[bytes]]
"""Fetches a JWKS document by URL, returning the raw body."""


@dataclass(frozen=True, slots=True)
class EntraConfig:
    """Which tokens this API accepts.

    Attributes:
        api_client_id (str): The API registration's client id: the access-token ``aud``.
        spa_client_id (str): The web client's id: the only allowed ``azp``, and the
            step-up ID token's ``aud``.
        tenants (frozenset[UUID]): Directories whose tokens are accepted.
    """

    api_client_id: str
    spa_client_id: str
    tenants: frozenset[UUID]

    def __post_init__(self) -> None:
        """Keep the two token kinds apart.

        Raises:
            ValueError: If the API and web client share one id, which would let an ID
                token pass as an access token's audience or the reverse.
        """
        if self.api_client_id == self.spa_client_id:
            raise ValueError("the API and the web client need separate registrations")


def issuer(tid: UUID) -> str:
    """The v2 issuer for a directory.

    Args:
        tid (UUID): Directory id.

    Returns:
        str: The exact ``iss`` value.
    """
    return f"https://login.microsoftonline.com/{tid}/v2.0"


def jwks_url(tid: UUID) -> str:
    """The v2 signing-key document for a directory.

    Args:
        tid (UUID): Directory id.

    Returns:
        str: The fixed HTTPS URL.
    """
    return f"https://login.microsoftonline.com/{tid}/discovery/v2.0/keys"


def https_fetch(client: httpx.AsyncClient) -> Fetch:
    """Build a fetcher on a client that never follows redirects, with a size cap.

    Args:
        client (httpx.AsyncClient): Configured with ``follow_redirects=False``.

    Returns:
        Fetch: The fetcher.
    """

    async def fetch(url: str) -> bytes:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise KeysUnavailableError(f"key document status {response.status_code}")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_JWKS_BYTES:
                    raise KeysUnavailableError("key document too large")
            return bytes(body)

    return fetch


def _uuid(value: Any) -> UUID:
    # Canonical lower-case form only, so one person can't appear under two spellings.
    if not isinstance(value, str):
        raise InvalidTokenError("identifier claim is not a string")
    try:
        parsed = UUID(value)
    except ValueError:
        raise InvalidTokenError("identifier claim is not a UUID") from None
    if str(parsed) != value:
        raise InvalidTokenError("identifier claim is not canonical")
    return parsed


# Latest NumericDate accepted (2100-01-01): any real token is far below it, and every
# value up to it converts to a datetime on every platform.
_MAX_NUMERIC_DATE = 4_102_444_800


def _numeric_date(claims: dict[str, Any], name: str) -> int:
    value = claims[name]
    # bool is an int subclass; strings and floats are refused outright.
    if type(value) is not int:
        raise InvalidTokenError(f"{name} is not an integer NumericDate")
    if not 0 < value < _MAX_NUMERIC_DATE:
        raise InvalidTokenError(f"{name} is out of range")
    return value


def _utc(value: int) -> datetime:
    return datetime.fromtimestamp(value, UTC)


@dataclass
class _Entry:
    keys: dict[str, jwt.PyJWK]
    fetched_at: float


@dataclass
class _Attempt:
    at: float
    succeeded: bool


class _KeyCache:
    """Per-tenant signing keys with bounded, single-flight refresh.

    The outcome of the latest fetch decides how a missing key is reported until the
    next fetch is allowed: after a failure it stays unavailable (503); after a success
    it's an unknown key (401). Keys from the last good fetch serve until their TTL.
    """

    def __init__(self, fetch: Fetch, monotonic: Callable[[], float]) -> None:
        self._fetch = fetch
        self._monotonic = monotonic
        self._entries: dict[UUID, _Entry] = {}
        self._attempts: dict[UUID, _Attempt] = {}
        self._locks: dict[UUID, asyncio.Lock] = {}

    async def key(self, tid: UUID, kid: str) -> jwt.PyJWK:
        entry = self._entries.get(tid)
        if entry is not None and self._live(entry) and kid in entry.keys:
            return entry.keys[kid]
        async with self._locks.setdefault(tid, asyncio.Lock()):
            now = self._monotonic()
            entry = self._entries.get(tid)
            live = entry is not None and self._live(entry)
            if entry is not None and live and kid in entry.keys:
                return entry.keys[kid]
            # A live cache with a missing kid waits the full refresh interval; with no
            # usable cache, only a short back-off after a failure.
            wait = REFRESH_INTERVAL_SECONDS if live else FAILED_FETCH_BACKOFF_SECONDS
            last = self._attempts.get(tid)
            if last is not None and now - last.at < wait and (live or not last.succeeded):
                if last.succeeded:
                    raise InvalidTokenError("unknown signing key")
                raise KeysUnavailableError("latest key fetch failed")
            try:
                keys = await self._load(tid)
            except KeysUnavailableError:
                self._attempts[tid] = _Attempt(now, succeeded=False)
                raise
            self._attempts[tid] = _Attempt(now, succeeded=True)
            self._entries[tid] = _Entry(keys, now)
        if kid in keys:
            return keys[kid]
        raise InvalidTokenError("unknown signing key")

    def _live(self, entry: _Entry) -> bool:
        return self._monotonic() - entry.fetched_at < KEY_TTL_SECONDS

    async def _load(self, tid: UUID) -> dict[str, jwt.PyJWK]:
        try:
            async with asyncio.timeout(FETCH_BUDGET_SECONDS) as budget:
                body = await self._fetch(jwks_url(tid))
        except KeysUnavailableError:
            raise
        except Exception as exc:  # timeout, connection, TLS: all mean "unavailable"
            raise KeysUnavailableError(f"key fetch failed: {type(exc).__name__}") from None
        # A fetch that swallowed its cancellation and returned late is still too late.
        if budget.expired():
            raise KeysUnavailableError("key fetch exceeded its budget")
        if len(body) > MAX_JWKS_BYTES:
            raise KeysUnavailableError("key document too large")
        try:
            keys = _parse_keys(json.loads(body), tid)
        except (ValueError, KeyError, TypeError, jwt.PyJWTError):
            raise KeysUnavailableError("key document malformed") from None
        if not keys:
            raise KeysUnavailableError("key document has no usable key")
        return keys


def _parse_keys(document: Any, tid: UUID) -> dict[str, jwt.PyJWK]:
    entries = document["keys"]
    if not isinstance(entries, list) or len(entries) > MAX_KEYS:
        raise ValueError("bad key list")
    # Microsoft may publish a key's issuer: this tenant's, or the multi-tenant template.
    allowed_issuers = {issuer(tid), "https://login.microsoftonline.com/{tenantid}/v2.0"}
    keys: dict[str, jwt.PyJWK] = {}
    seen: dict[str, tuple[Any, Any]] = {}
    for item in entries:
        if not isinstance(item, dict) or item.get("kty") != "RSA":
            continue
        kid = item.get("kid")
        if not isinstance(kid, str) or item.get("use", "sig") != "sig":
            continue
        if "issuer" in item and item["issuer"] not in allowed_issuers:
            continue
        material = (item.get("n"), item.get("e"))
        if kid in seen and seen[kid] != material:
            raise ValueError("one kid with two different keys")
        seen[kid] = material
        public = {k: item[k] for k in ("kty", "kid", "n", "e") if k in item}
        keys[kid] = jwt.PyJWK(public, algorithm="RS256")
    return keys


class EntraVerifier:
    """Implements :class:`spa.app.identity.TokenVerifier` for Microsoft Entra."""

    def __init__(
        self,
        config: EntraConfig,
        fetch: Fetch,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Configure the verifier.

        Args:
            config (EntraConfig): Accepted audiences, client and tenants.
            fetch (Fetch): Fetches key documents; tests pass a local one.
            clock (Callable[[], float]): Wall clock for ``iat`` checks.
            monotonic (Callable[[], float]): Clock for cache ages.
        """
        self._config = config
        self._keys = _KeyCache(fetch, monotonic)
        self._clock = clock

    async def verify_access(self, raw: str) -> AccessClaims:
        """Verify a delegated v2 access token for this API.

        Args:
            raw (str): The bearer token.

        Returns:
            AccessClaims: The verified subject and sign-in session.

        Raises:
            InvalidTokenError: The token is not acceptable.
            KeysUnavailableError: Signing keys couldn't be obtained.
        """
        claims = await self._decode(raw, self._config.api_client_id, ACCESS_REQUIRED)
        scopes = claims["scp"].split(" ") if isinstance(claims["scp"], str) else []
        if SCOPE not in scopes:
            raise InvalidTokenError("scope missing")
        if claims.get("idtyp") == "app":
            raise InvalidTokenError("app-only token")
        if claims["azp"] != self._config.spa_client_id:
            raise InvalidTokenError("client not allowed")
        return AccessClaims(
            oid=_uuid(claims["oid"]),
            tid=_uuid(claims["tid"]),
            sid=claims["sid"],
            replay_auth_time=_utc(self._auth_time(claims)),
        )

    async def verify_id(self, raw: str) -> IdClaims:
        """Verify an ID token issued to the web client by an interactive sign-in.

        Args:
            raw (str): The ID token.

        Returns:
            IdClaims: Subject, sign-in session, nonce and authentication time.

        Raises:
            InvalidTokenError: The token is not acceptable.
            KeysUnavailableError: Signing keys couldn't be obtained.
        """
        claims = await self._decode(raw, self._config.spa_client_id, ID_REQUIRED)
        nonce = claims["nonce"]
        if not isinstance(nonce, str) or not 1 <= len(nonce) <= 256:
            raise InvalidTokenError("nonce malformed")
        auth_time = self._auth_time(claims)
        return IdClaims(
            oid=_uuid(claims["oid"]),
            tid=_uuid(claims["tid"]),
            sid=claims["sid"],
            nonce=nonce,
            auth_time=_utc(auth_time),
        )

    def _auth_time(self, claims: dict[str, Any]) -> int:
        value = _numeric_date(claims, "auth_time")
        if value > self._clock() + LEEWAY_SECONDS:
            raise InvalidTokenError("auth_time is in the future")
        return value

    async def _decode(self, raw: str, audience: str, required: Collection[str]) -> dict[str, Any]:
        if not isinstance(raw, str) or len(raw.encode()) > MAX_TOKEN_BYTES:
            raise InvalidTokenError("token too large")
        try:
            header = jwt.get_unverified_header(raw)
            unverified = jwt.decode(raw, options={"verify_signature": False})
        except jwt.PyJWTError:
            raise InvalidTokenError("token malformed") from None
        if header.get("alg") != "RS256":
            raise InvalidTokenError("algorithm not allowed")
        kid = header.get("kid")
        if not isinstance(kid, str) or not 1 <= len(kid) <= 128:
            raise InvalidTokenError("key id missing")
        # The tenant picks which allow-listed authority's keys to use; it's checked
        # again, against the signed issuer, after verification.
        tid = _uuid(unverified.get("tid"))
        if tid not in self._config.tenants:
            raise InvalidTokenError("tenant not allowed")
        key = await self._keys.key(tid, kid)
        try:
            claims: dict[str, Any] = jwt.decode(
                raw,
                key,
                algorithms=["RS256"],
                audience=audience,
                issuer=issuer(tid),
                leeway=LEEWAY_SECONDS,
                options={"require": list(required), "strict_aud": True},
            )
        except jwt.PyJWTError as exc:
            raise InvalidTokenError(f"verification failed: {type(exc).__name__}") from None
        for name in ("exp", "nbf", "iat"):
            _numeric_date(claims, name)
        if claims["iat"] > self._clock() + LEEWAY_SECONDS:
            raise InvalidTokenError("issued in the future")
        if claims["ver"] != "2.0":
            raise InvalidTokenError("not a v2 token")
        if _uuid(claims["tid"]) != tid:
            raise InvalidTokenError("tenant mismatch")
        sid = claims["sid"]
        if not isinstance(sid, str) or not _SID.fullmatch(sid):
            raise InvalidTokenError("session id malformed")
        return claims
