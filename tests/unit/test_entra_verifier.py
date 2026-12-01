"""The Entra verifier accepts only delegated v2 tokens for this API, and keys stay bounded."""

import asyncio
import contextlib
import json
from typing import Any

import jwt
import pytest

from spa.adapters import entra
from spa.adapters.entra import ACCESS_REQUIRED, ID_REQUIRED, issuer
from spa.app.errors import InvalidTokenError, KeysUnavailableError
from tests.tokens import (
    API,
    DIRECTORY,
    OTHER_DIRECTORY,
    SID,
    SUBJECT,
    WEB,
    Issuer,
    access_claims,
    id_claims,
    new_key,
    public_jwk,
    verifier,
)


@pytest.fixture
def provider() -> Issuer:
    issuer_ = Issuer()
    issuer_.add_key()
    return issuer_


async def test_a_valid_access_token_yields_only_the_verified_subject(provider: Issuer) -> None:
    claims = await verifier(provider).verify_access(provider.sign(access_claims()))
    assert (claims.oid, claims.tid, claims.sid) == (SUBJECT, DIRECTORY, SID)
    assert str(SUBJECT) not in repr(claims) and SID not in repr(claims)


async def test_a_valid_id_token_carries_nonce_and_auth_time(provider: Issuer) -> None:
    proof = await verifier(provider).verify_id(
        provider.sign(id_claims("n-1", auth_time=1_700_000_000))
    )
    assert proof.nonce == "n-1" and int(proof.auth_time.timestamp()) == 1_700_000_000
    assert "n-1" not in repr(proof)


ACCESS_REJECTIONS: list[tuple[str, dict[str, Any]]] = [
    ("expired", {"exp": 1_000_000_000}),
    ("not yet valid", {"nbf": 4_000_000_000}),
    ("issued in the future", {"iat": 4_000_000_000}),
    ("wrong audience", {"aud": WEB}),
    ("audience list", {"aud": [API, WEB]}),
    ("api uri audience", {"aud": f"api://{API}"}),
    ("wrong issuer", {"iss": issuer(OTHER_DIRECTORY)}),
    ("v1 issuer", {"iss": f"https://sts.windows.net/{DIRECTORY}/"}),
    ("v1 token", {"ver": "1.0"}),
    ("scope missing", {"scp": "User.Read"}),
    ("scope as substring", {"scp": "access_as_user_admin"}),
    ("scope not a string", {"scp": ["access_as_user"]}),
    ("app-only marker", {"idtyp": "app"}),
    ("unknown client", {"azp": "a0000000-0000-4000-8000-0000000000c3"}),
    ("upper-case oid", {"oid": "2000000A-0000-4000-8000-00000000000B"}),
    ("oid not a uuid", {"oid": "someone"}),
    ("malformed sid", {"sid": "bad sid with spaces"}),
    ("sid not a string", {"sid": 7}),
    ("bool exp", {"exp": True}),
    ("string iat", {"iat": "1700000000"}),
    ("float nbf", {"nbf": 1.5}),
    ("bool auth_time", {"auth_time": True}),
    ("string auth_time", {"auth_time": "1700000000"}),
    ("huge auth_time", {"auth_time": 10**20}),
    ("negative auth_time", {"auth_time": -1}),
    ("future auth_time", {"auth_time": 4_000_000_000}),
]


@pytest.mark.parametrize(
    ("case", "change"), ACCESS_REJECTIONS, ids=[c for c, _ in ACCESS_REJECTIONS]
)
async def test_access_token_rejections(provider: Issuer, case: str, change: dict[str, Any]) -> None:
    with pytest.raises(InvalidTokenError):
        await verifier(provider).verify_access(provider.sign(access_claims(**change)))


@pytest.mark.parametrize("claim", ACCESS_REQUIRED)
async def test_every_required_access_claim_is_required(provider: Issuer, claim: str) -> None:
    claims = access_claims()
    del claims[claim]
    with pytest.raises(InvalidTokenError):
        await verifier(provider).verify_access(provider.sign(claims))


@pytest.mark.parametrize("claim", ID_REQUIRED)
async def test_every_required_id_claim_is_required(provider: Issuer, claim: str) -> None:
    claims = id_claims("n")
    del claims[claim]
    with pytest.raises(InvalidTokenError):
        await verifier(provider).verify_id(provider.sign(claims))


async def test_an_id_token_is_never_an_access_token(provider: Issuer) -> None:
    with pytest.raises(InvalidTokenError):
        await verifier(provider).verify_access(provider.sign(id_claims("n")))


async def test_an_access_token_is_never_a_step_up_proof(provider: Issuer) -> None:
    with pytest.raises(InvalidTokenError):
        await verifier(provider).verify_id(provider.sign(access_claims(nonce="n", auth_time=1)))


async def test_an_app_only_token_is_rejected(provider: Issuer) -> None:
    claims = access_claims(scp=None, roles=["Everything"], idtyp="app")
    with pytest.raises(InvalidTokenError):
        await verifier(provider).verify_access(provider.sign(claims))


@pytest.mark.parametrize("auth_time", [True, "1700000000", 1.5])
async def test_id_token_auth_time_must_be_an_integer(provider: Issuer, auth_time: Any) -> None:
    with pytest.raises(InvalidTokenError):
        await verifier(provider).verify_id(provider.sign(id_claims("n", auth_time=auth_time)))


async def test_only_rs256_is_accepted(provider: Issuer) -> None:
    unsigned = jwt.encode(access_claims(), "", algorithm="none", headers={"kid": "k1"})
    hmac_signed = jwt.encode(access_claims(), "x" * 32, algorithm="HS256", headers={"kid": "k1"})
    rs512 = jwt.encode(
        access_claims(), provider.keys[DIRECTORY]["k1"], algorithm="RS512", headers={"kid": "k1"}
    )
    for token in (unsigned, hmac_signed, rs512):
        with pytest.raises(InvalidTokenError):
            await verifier(provider).verify_access(token)


async def test_a_foreign_key_with_a_known_kid_fails(provider: Issuer) -> None:
    forged = provider.sign(access_claims(), key=new_key())
    with pytest.raises(InvalidTokenError):
        await verifier(provider).verify_access(forged)


async def test_header_urls_and_embedded_keys_are_ignored(provider: Issuer) -> None:
    attacker = new_key()
    headers = {
        "jku": "https://attacker.example/keys",
        "x5u": "https://attacker.example/c",
        "jwk": public_jwk(attacker, "k1"),
    }
    forged = provider.sign(access_claims(), key=attacker, headers=headers)
    with pytest.raises(InvalidTokenError):
        await verifier(provider).verify_access(forged)
    assert all("attacker" not in url for url in provider.fetches)


async def test_a_directory_outside_the_allow_list_is_never_fetched(provider: Issuer) -> None:
    provider.add_key(OTHER_DIRECTORY)
    token = provider.sign(
        access_claims(tid=str(OTHER_DIRECTORY), iss=issuer(OTHER_DIRECTORY)), tid=OTHER_DIRECTORY
    )
    with pytest.raises(InvalidTokenError):
        await verifier(provider).verify_access(token)
    assert provider.fetches == []


async def test_tid_must_match_the_signed_issuer(provider: Issuer) -> None:
    # The tid claim picks the keys; a token can't borrow another directory's issuer.
    provider.add_key(OTHER_DIRECTORY)
    v = verifier(provider, DIRECTORY, OTHER_DIRECTORY)
    signed_by_home = provider.sign(access_claims(tid=str(OTHER_DIRECTORY)))
    signed_by_other = provider.sign(access_claims(tid=str(OTHER_DIRECTORY)), tid=OTHER_DIRECTORY)
    for token in (signed_by_home, signed_by_other):
        with pytest.raises(InvalidTokenError):
            await v.verify_access(token)


@pytest.mark.parametrize("token", ["", "not-a-jwt", "a.b.c"])
async def test_malformed_tokens_are_refused(provider: Issuer, token: str) -> None:
    with pytest.raises(InvalidTokenError):
        await verifier(provider).verify_access(token)


async def test_oversized_tokens_are_refused_before_parsing(provider: Issuer) -> None:
    token = provider.sign(access_claims(padding="x" * 17_000))
    with pytest.raises(InvalidTokenError, match="too large"):
        await verifier(provider).verify_access(token)
    assert provider.fetches == []


# --- Keys: cached, bounded refresh, unavailable vs invalid ---


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_keys_are_fetched_once_and_cached(provider: Issuer) -> None:
    v = verifier(provider)
    for _ in range(3):
        await v.verify_access(provider.sign(access_claims()))
    assert len(provider.fetches) == 1


async def test_an_unknown_kid_refreshes_at_most_once_per_interval(provider: Issuer) -> None:
    clock = Clock()
    v = verifier(provider, monotonic=clock)
    await v.verify_access(provider.sign(access_claims()))
    rogue = new_key()
    for _ in range(5):
        with pytest.raises(InvalidTokenError):
            await v.verify_access(provider.sign(access_claims(), kid="random", key=rogue))
    assert len(provider.fetches) == 1  # within five minutes of the last fetch: no refresh
    clock.now += entra.REFRESH_INTERVAL_SECONDS
    with pytest.raises(InvalidTokenError):
        await v.verify_access(provider.sign(access_claims(), kid="random", key=rogue))
    assert len(provider.fetches) == 2


async def test_key_rotation_is_picked_up_after_the_interval(provider: Issuer) -> None:
    clock = Clock()
    v = verifier(provider, monotonic=clock)
    await v.verify_access(provider.sign(access_claims()))
    provider.add_key(kid="k2")
    clock.now += entra.REFRESH_INTERVAL_SECONDS
    await v.verify_access(provider.sign(access_claims(), kid="k2"))
    assert len(provider.fetches) == 2


async def test_concurrent_unknown_kids_share_one_fetch(provider: Issuer) -> None:
    v = verifier(provider)
    rogue = new_key()
    tokens = [provider.sign(access_claims(), kid=f"r{i}", key=rogue) for i in range(20)]
    results = await asyncio.gather(*(v.verify_access(t) for t in tokens), return_exceptions=True)
    assert all(isinstance(r, InvalidTokenError) for r in results)
    assert len(provider.fetches) == 1


async def test_cached_keys_serve_until_expiry_then_an_outage_is_unavailable(
    provider: Issuer,
) -> None:
    clock = Clock()
    v = verifier(provider, monotonic=clock)
    await v.verify_access(provider.sign(access_claims()))
    provider.fail = True
    await v.verify_access(provider.sign(access_claims()))  # cached key, no fetch needed
    clock.now += entra.KEY_TTL_SECONDS
    with pytest.raises(KeysUnavailableError):
        await v.verify_access(provider.sign(access_claims()))


async def test_a_failed_fetch_is_unavailable_and_backs_off(provider: Issuer) -> None:
    provider.fail = True
    v = verifier(provider)
    for _ in range(3):
        with pytest.raises(KeysUnavailableError):
            await v.verify_access(provider.sign(access_claims()))
    assert len(provider.fetches) == 1


async def test_a_slow_fetch_is_cut_off(provider: Issuer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entra, "FETCH_BUDGET_SECONDS", 0.05)

    async def slow(url: str) -> bytes:
        await asyncio.sleep(5)
        return b""

    v = entra.EntraVerifier(verifier(provider)._config, slow)
    with pytest.raises(KeysUnavailableError):
        await v.verify_access(provider.sign(access_claims()))


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        json.dumps({"keys": "nope"}).encode(),
        json.dumps(
            {
                "keys": [
                    {"kty": "RSA", "kid": str(i), "n": "AQAB", "e": "AQAB"}
                    for i in range(entra.MAX_KEYS + 1)
                ]
            }
        ).encode(),
        b"{" + b" " * entra.MAX_JWKS_BYTES + b"}",
    ],
    ids=["not json", "keys not a list", "too many keys", "too large"],
)
async def test_a_bad_key_document_is_unavailable(provider: Issuer, body: bytes) -> None:
    async def fetch(url: str) -> bytes:
        return body

    v = entra.EntraVerifier(verifier(provider)._config, fetch)
    with pytest.raises(KeysUnavailableError):
        await v.verify_access(provider.sign(access_claims()))


async def test_https_fetch_refuses_redirects_and_large_bodies() -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://attacker.example/keys"})
        return httpx.Response(200, content=b"x" * (entra.MAX_JWKS_BYTES + 1))

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
        fetch = entra.https_fetch(client)
        with pytest.raises(KeysUnavailableError):
            await fetch("https://login.example/redirect")
        with pytest.raises(KeysUnavailableError):
            await fetch("https://login.example/big")


# --- R20-02: a failed refresh stays "unavailable" until the next allowed fetch ---


async def test_a_missing_kid_after_a_failed_refresh_stays_unavailable(provider: Issuer) -> None:
    clock = Clock()
    v = verifier(provider, monotonic=clock)
    await v.verify_access(provider.sign(access_claims()))  # cache k1
    provider.add_key(kid="k2")
    clock.now += entra.REFRESH_INTERVAL_SECONDS
    provider.fail = True
    rotated = provider.sign(access_claims(), kid="k2")
    for _ in range(3):  # first try fetches and fails; later ones don't fetch again
        with pytest.raises(KeysUnavailableError):
            await v.verify_access(rotated)
    results = await asyncio.gather(
        *(v.verify_access(rotated) for _ in range(5)), return_exceptions=True
    )
    assert all(isinstance(r, KeysUnavailableError) for r in results)
    assert len(provider.fetches) == 2
    await v.verify_access(provider.sign(access_claims()))  # known cached key still works
    provider.fail = False
    clock.now += entra.REFRESH_INTERVAL_SECONDS  # next allowed fetch succeeds
    await v.verify_access(rotated)
    rogue = provider.sign(access_claims(), kid="never", key=new_key())
    with pytest.raises(InvalidTokenError):  # after a success, unknown is 401
        await v.verify_access(rogue)
    assert len(provider.fetches) == 3


def _document(*items: dict[str, Any]) -> bytes:
    return json.dumps({"keys": list(items)}).encode()


async def _with(body: bytes, provider: Issuer) -> None:
    async def fetch(url: str) -> bytes:
        return body

    await entra.EntraVerifier(verifier(provider)._config, fetch).verify_access(
        provider.sign(access_claims())
    )


async def test_a_document_without_usable_keys_is_unavailable(provider: Issuer) -> None:
    jwk = public_jwk(provider.keys[DIRECTORY]["k1"], "k1")
    for body in (
        _document(),
        _document({**jwk, "use": "enc"}),
        _document({"kty": "EC", "kid": "k1"}),
    ):
        with pytest.raises(KeysUnavailableError):
            await _with(body, provider)


async def test_one_kid_with_two_different_keys_is_refused(provider: Issuer) -> None:
    jwk = public_jwk(provider.keys[DIRECTORY]["k1"], "k1")
    other = public_jwk(new_key(), "k1")
    with pytest.raises(KeysUnavailableError):
        await _with(_document(jwk, other), provider)
    await _with(_document(jwk, jwk), provider)  # an exact duplicate is harmless


async def test_a_key_published_for_another_issuer_is_not_used(provider: Issuer) -> None:
    jwk = public_jwk(provider.keys[DIRECTORY]["k1"], "k1")
    template = "https://login.microsoftonline.com/{tenantid}/v2.0"
    await _with(_document({**jwk, "issuer": template}), provider)
    await _with(_document({**jwk, "issuer": issuer(DIRECTORY)}), provider)
    foreign = {**jwk, "issuer": issuer(OTHER_DIRECTORY)}
    with pytest.raises(KeysUnavailableError):  # the only key is unusable
        await _with(_document(foreign), provider)


async def test_a_fetch_that_ignores_cancellation_still_counts_as_late(
    provider: Issuer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(entra, "FETCH_BUDGET_SECONDS", 0.05)
    good = _document(public_jwk(provider.keys[DIRECTORY]["k1"], "k1"))

    async def stubborn(url: str) -> bytes:
        # Misbehaves: swallows the cancellation and returns anyway.
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(1)
        return good

    v = entra.EntraVerifier(verifier(provider)._config, stubborn)
    with pytest.raises(KeysUnavailableError):
        await v.verify_access(provider.sign(access_claims()))


# --- R20-01: unrepresentable or out-of-range times are refused, never crash ---


@pytest.mark.parametrize("value", [10**20, -1, 0, 4_102_444_800, 2**63])
async def test_out_of_range_auth_time_is_refused(provider: Issuer, value: int) -> None:
    with pytest.raises(InvalidTokenError):
        await verifier(provider).verify_id(provider.sign(id_claims("n", auth_time=value)))


@pytest.mark.parametrize("claim", ["exp", "nbf"])
@pytest.mark.parametrize("value", [10**20, -1])
async def test_out_of_range_token_times_are_refused(
    provider: Issuer, claim: str, value: int
) -> None:
    with pytest.raises(InvalidTokenError):
        await verifier(provider).verify_access(provider.sign(access_claims(**{claim: value})))


def test_the_api_and_web_client_must_differ() -> None:
    with pytest.raises(ValueError):
        entra.EntraConfig(api_client_id=API, spa_client_id=API, tenants=frozenset({DIRECTORY}))
