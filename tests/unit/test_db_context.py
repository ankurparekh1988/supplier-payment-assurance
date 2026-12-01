from datetime import date
from uuid import uuid4

import pytest

from spa.db.context import (
    KEYS,
    AuthMode,
    Engagement,
    IdentityContext,
    TenantContext,
    settings_for,
)

ENGAGEMENT = Engagement(
    uuid4(), date(2026, 1, 1), date(2026, 3, 31), frozenset({"payment", "case"})
)


def test_every_key_is_written_for_every_context() -> None:
    contexts: list[IdentityContext | TenantContext] = [
        IdentityContext(uuid4(), uuid4()),
        TenantContext(uuid4(), AuthMode.MEMBER),
        TenantContext(uuid4(), AuthMode.AUDITOR, engagement=ENGAGEMENT),
    ]
    for context in contexts:
        assert list(settings_for(context)) == list(KEYS)


def test_identity_context_selects_no_tenant() -> None:
    values = settings_for(IdentityContext(uuid4(), uuid4()))
    assert values["app.tenant_id"] == "" and values["app.auth_mode"] == ""


def test_service_context_carries_no_subject() -> None:
    values = settings_for(TenantContext(uuid4(), AuthMode.SERVICE, perm_screening=True))
    assert values["app.auth_oid"] == "" and values["app.auth_tid"] == ""
    assert values["app.perm_screening"] == "on" and values["app.eng_classes"] == ""


def test_a_human_tenant_context_carries_the_verified_subject() -> None:
    subject = IdentityContext(uuid4(), uuid4())
    values = settings_for(TenantContext(uuid4(), AuthMode.MEMBER, subject=subject))
    assert values["app.auth_oid"] == str(subject.subject_oid)
    assert values["app.auth_tid"] == str(subject.directory_tid)


def test_service_work_cannot_carry_a_person() -> None:
    with pytest.raises(ValueError):
        TenantContext(uuid4(), AuthMode.SERVICE, subject=IdentityContext(uuid4(), uuid4()))


def test_auditor_engagement_is_written_in_full() -> None:
    values = settings_for(TenantContext(uuid4(), AuthMode.AUDITOR, engagement=ENGAGEMENT))
    assert values["app.eng_from"] == "2026-01-01" and values["app.eng_to"] == "2026-03-31"
    assert values["app.eng_classes"] == "case,payment"
    assert values["app.perm_screening"] == "off"


def test_auditors_need_an_engagement_and_others_must_not_have_one() -> None:
    with pytest.raises(ValueError):
        TenantContext(uuid4(), AuthMode.AUDITOR)
    with pytest.raises(ValueError):
        TenantContext(uuid4(), AuthMode.MEMBER, engagement=ENGAGEMENT)


@pytest.mark.parametrize("classes", [set(), {"pay,ment"}, {"Payment"}, {""}, {"1st"}])
def test_engagement_classes_must_be_plain_identifiers(classes: set[str]) -> None:
    with pytest.raises(ValueError):
        Engagement(uuid4(), date(2026, 1, 1), date(2026, 2, 1), frozenset(classes))


def test_engagement_period_must_not_be_reversed() -> None:
    with pytest.raises(ValueError):
        Engagement(uuid4(), date(2026, 2, 1), date(2026, 1, 1), frozenset({"payment"}))
