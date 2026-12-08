import pytest
from pydantic import ValidationError

from spa.settings import StoreSettings

CLIENT = "0a000000-0000-4000-8000-00000000000b"
TENANT = "0c000000-0000-4000-8000-00000000000d"
URL = "https://spadata.blob.core.windows.net"


def test_the_emulator_is_the_only_connection_string(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPA_STORE_CONNECTION", "UseDevelopmentStorage=true")
    assert StoreSettings().connection is not None
    monkeypatch.setenv("SPA_STORE_CONNECTION", "DefaultEndpointsProtocol=https;AccountKey=x")
    with pytest.raises(ValidationError, match="local emulator"):
        StoreSettings()


def test_azure_needs_an_entra_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPA_STORE_ACCOUNT_URL", URL)
    with pytest.raises(ValidationError, match="SPA_STORE_AZURE_CLIENT_ID"):
        StoreSettings()
    monkeypatch.setenv("SPA_STORE_AZURE_CLIENT_ID", CLIENT)
    monkeypatch.setenv("SPA_STORE_AZURE_TENANT_ID", TENANT)
    assert StoreSettings().account_url == URL


@pytest.mark.parametrize(
    "url", ["http://spadata.blob.core.windows.net", "https://evil.example", f"{URL}/container"]
)
def test_only_a_blob_account_endpoint_is_accepted(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("SPA_STORE_ACCOUNT_URL", url)
    monkeypatch.setenv("SPA_STORE_AZURE_CLIENT_ID", CLIENT)
    monkeypatch.setenv("SPA_STORE_AZURE_TENANT_ID", TENANT)
    with pytest.raises(ValidationError, match=r"blob\.core\.windows\.net"):
        StoreSettings()


def test_exactly_one_target(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="exactly one"):
        StoreSettings()
