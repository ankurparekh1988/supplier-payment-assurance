"""AC5 and AC6: keyless, trusted endpoints only, and no provider call without a reservation."""

from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from spa.adapters.metered import AzureAiConfig, azure_clients
from spa.app.ai import Refusal, RefusalReason, Stage, screen_untrusted
from spa.settings import AiSettings
from tests.unit.ai import fixtures
from tests.unit.ai.support import FakeCredential, RecordingGate

CLIENT = "00000000-0000-4000-8000-000000000001"
AZURE: dict[str, Any] = {
    "mode": "azure",
    "openai_endpoint": "https://synthetic-aoai.openai.azure.com",
    "safety_endpoint": "https://synthetic-safety.cognitiveservices.azure.com/",
    "language_endpoint": "https://synthetic-lang.cognitiveservices.azure.com",
    "chat_deployment": "chat-synthetic",
    "embedding_deployment": "embed-synthetic",
    "azure_client_id": CLIENT,
}


def settings(**overrides: Any) -> AiSettings:
    return AiSettings.model_validate({**AZURE, **overrides})


def test_fake_is_the_default_and_takes_no_azure_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("MODE", "OPENAI_ENDPOINT", "AZURE_CLIENT_ID"):
        monkeypatch.delenv(f"SPA_AI_{name}", raising=False)
    assert AiSettings().mode == "fake"
    with pytest.raises(ValidationError, match="SPA_AI_MODE=azure"):
        AiSettings(openai_endpoint=AZURE["openai_endpoint"])


def test_valid_azure_settings_are_normalized_origins() -> None:
    s = settings()
    assert s.safety_endpoint == "https://synthetic-safety.cognitiveservices.azure.com"
    assert s.openai_scope == "https://cognitiveservices.azure.com/.default"


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://synthetic.openai.azure.com",
        "https://synthetic.example.com",
        "https://openai.azure.com",
        "https://a.b.openai.azure.com",
        "https://synthetic.openai.azure.com/openai/v1",
        "https://synthetic.openai.azure.com?x=1",
        "https://user:pw@synthetic.openai.azure.com",
        "https://synthetic.openai.azure.com:8443",
        "https://synthetic.openai.azure.com#f",
        "https://synthetic.openai.azure.com.evil.example",
    ],
)
def test_untrusted_endpoints_are_refused(endpoint: str) -> None:
    with pytest.raises(ValidationError, match="SPA_AI_OPENAI_ENDPOINT"):
        settings(openai_endpoint=endpoint)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("openai_scope", "https://management.azure.com/.default"),
        ("cognitive_scope", "https://ai.azure.com/.default"),
        ("cognitive_scope", "https://ossrdbms-aad.database.windows.net/.default"),
    ],
)
def test_scopes_must_match_their_service(field: str, value: str) -> None:
    with pytest.raises(ValidationError, match="scope"):
        settings(**{field: value})


@pytest.mark.parametrize(
    "overrides",
    [
        {"chat_deployment": None},
        {"embedding_deployment": "has space"},
        {"language_endpoint": None},
        {"auth": "password"},
        {"azure_client_id": "not-a-uuid"},
        {"auth": "entra-oidc"},  # needs a tenant
    ],
)
def test_incomplete_azure_settings_are_refused(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        settings(**overrides)


def test_no_key_setting_exists() -> None:
    assert not [name for name in AiSettings.model_fields if "key" in name]


async def test_refused_reservations_request_no_token_and_call_no_service() -> None:
    journal: list[tuple[Any, ...]] = []

    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no provider call after a refused reservation")

    ai = settings()
    config = AzureAiConfig(
        openai_endpoint=ai.openai_endpoint or "",
        safety_endpoint=ai.safety_endpoint or "",
        language_endpoint=ai.language_endpoint or "",
        chat_deployment=ai.chat_deployment or "",
        embedding_deployment=ai.embedding_deployment or "",
        openai_scope=ai.openai_scope,
        cognitive_scope=ai.cognitive_scope,
    )
    credential = FakeCredential(journal, fail=True)
    gate = RecordingGate(refuse=RefusalReason.SPEND_REFUSED)
    async with azure_clients(config, credential, transport=httpx.MockTransport(never)) as ports_for:
        ports = ports_for(gate)
        refused = Refusal(RefusalReason.SPEND_REFUSED, Stage.BEFORE_SENT)
        assert await screen_untrusted(ports.shield, ports.pii, fixtures.TENANT, "q", []) == refused
        assert await ports.embedder.embed(["x"]) == refused
        context = await fixtures.screened_context()
        assert await ports.chat.complete(fixtures.chat_request(context)) == refused
        assert await ports.pii.detect(fixtures.TENANT, ["x"]) == refused
    assert journal == []
    assert credential.closed


def test_ai_calls_are_signed_by_the_managed_identity_unless_a_local_run_says_otherwise() -> None:
    from spa.main import ai_identity

    assert settings().credential == "managed-identity"
    assert type(ai_identity(settings())).__name__ == "ManagedIdentityCredential"
    assert type(ai_identity(settings(credential="azure-cli"))).__name__ == "AzureCliCredential"
    with pytest.raises(ValidationError):
        settings(credential="client-secret")
