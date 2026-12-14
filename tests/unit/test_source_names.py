"""Every council adapter has a display name, so the UI never needs council-specific text."""

from spa.domain.sources import source_name
from spa.jobs import SOURCES


def test_every_registered_source_has_a_display_name() -> None:
    for adapter in SOURCES.values():
        code = adapter.spec.source
        assert source_name(code) != code, f"{code} needs a name in spa.domain.sources"


def test_an_unregistered_source_shows_its_code() -> None:
    assert source_name("example-spending") == "example-spending"
