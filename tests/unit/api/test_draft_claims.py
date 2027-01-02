"""A draft claim's wire shape: only a rule claim carries its clause."""

from fastapi.encoders import jsonable_encoder

from spa.api.investigations import DraftClaim, DraftRule

BASE = {"id": "k1", "predicate": "case_status", "stance": "context", "target": "case",
        "sentence": "The case status is review required.", "payments": []}  # fmt: skip


def test_a_claim_without_a_rule_keeps_its_stored_shape() -> None:
    claim = DraftClaim.model_validate(BASE)
    assert jsonable_encoder(claim) == BASE
    assert claim.model_dump(mode="json") == BASE


def test_a_rule_claim_carries_its_clause() -> None:
    rule = DraftRule(
        corpus="synthetic", label="Synthetic rule for testing.",
        publisher="Brackenford (fictional)", title="Rules", clause_id="P5",
        heading="Recovering duplicate payments", text="Recover.", version_label="Version 2",
        effective_from="2026-10-01", effective_to=None, licence="synthetic", licence_url=None,
        attribution="Synthetic.",
    )  # fmt: skip
    claim = DraftClaim.model_validate({**BASE, "target": "rule", "rule": rule.model_dump()})
    dumped = claim.model_dump(mode="json")
    assert dumped["rule"]["clause_id"] == "P5" and dumped["rule"]["effective_to"] is None
