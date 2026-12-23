"""Where the typed facts live: a pure domain type, re-exported by the agent's pack."""

import pytest

import spa.agent.pack
import spa.domain.facts


def test_typed_facts_import_from_domain_and_pack_reexport() -> None:
    # One class: the transport's request type and the pack share it without app → agent.
    assert spa.agent.pack.TypedFacts is spa.domain.facts.TypedFacts
    facts = spa.domain.facts.TypedFacts({"case": {"ref": "c1", "n": 2}})
    assert facts.as_json() == {"case": {"ref": "c1", "n": 2}}
    with pytest.raises(ValueError, match="closed code"):
        spa.domain.facts.TypedFacts({"note": "The supplier owns the recipient."})
