"""AC5 and AC6: keyless, trusted endpoints only, and no provider call without a reservation."""

import base64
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
    cli = settings(credential="azure-cli", azure_client_id=None)
    assert type(ai_identity(cli)).__name__ == "AzureCliCredential"
    with pytest.raises(ValidationError):
        settings(credential="client-secret")


LOCAL_RUN: dict[str, str] = {
    # The operator's documented environment for a run from a checkout (synthetic values).
    "SPA_DATABASE_URL": "postgresql+asyncpg://spa_worker@127.0.0.1:55432/spa",
    "SPA_DATABASE_PASSWORD": "p" * 16,  # deliberately low-entropy test value
    "SPA_WINDOW_STATE": "local-open",
    "SPA_QUEUE_CONNECTION": "UseDevelopmentStorage=true",
    "SPA_ENVELOPE_KEY": base64.b64encode(b"e" * 32).decode(),  # deliberately low-entropy
    "SPA_AI_MODE": "azure",
    "SPA_AI_OPENAI_ENDPOINT": "https://synthetic-aoai.openai.azure.com",
    "SPA_AI_SAFETY_ENDPOINT": "https://synthetic-safety.cognitiveservices.azure.com",
    "SPA_AI_LANGUAGE_ENDPOINT": "https://synthetic-lang.cognitiveservices.azure.com",
    "SPA_AI_CHAT_DEPLOYMENT": "chat-synthetic",
    "SPA_AI_EMBEDDING_DEPLOYMENT": "embed-synthetic",
    "SPA_AI_CREDENTIAL": "azure-cli",
    "SPA_LEDGER_TABLE_ENDPOINT": "https://synthetic.table.core.windows.net",
    "SPA_LEDGER_SNAPSHOT_CONTAINER_URL": "https://synthetic.blob.core.windows.net/ledger-snapshots",
    "SPA_LEDGER_AUTH": "entra-cli",
    "SPA_AGENT_PROMPT": "dup-investigate-rule/1",
    "SPA_AGENT_RETRIEVAL": "keyword",
}


def test_the_documented_local_run_environment_builds_every_setting_without_a_client_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from spa.settings import AgentSettings, JobSettings, LedgerSettings

    for name in ("SPA_AI_AZURE_CLIENT_ID", "SPA_AI_AZURE_TENANT_ID", "SPA_AI_AUTH"):
        monkeypatch.delenv(name, raising=False)
    for name, value in LOCAL_RUN.items():
        monkeypatch.setenv(name, value)
    ai = AiSettings()
    assert (ai.credential, ai.azure_client_id) == ("azure-cli", None)
    assert LedgerSettings().auth == "entra-cli"
    assert JobSettings().window_state == "local-open"
    agent = AgentSettings()
    assert (agent.prompt, agent.retrieval) == ("dup-investigate-rule/1", "keyword")


def test_a_client_id_is_refused_with_the_cli_credential_and_required_without_it() -> None:
    with pytest.raises(ValidationError, match="not used with SPA_AI_CREDENTIAL=azure-cli"):
        settings(credential="azure-cli")
    assert settings(credential="azure-cli", azure_client_id=None).azure_client_id is None
    with pytest.raises(ValidationError, match="SPA_AI_AZURE_CLIENT_ID"):
        settings(azure_client_id=None)  # the hosted managed identity still needs its id
