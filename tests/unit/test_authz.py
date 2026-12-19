"""The permission matrix, written out independently, and the Principal's guarantees."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from spa.app.authz import (
    MATRIX,
    SENSITIVE,
    HumanIdentity,
    Permission,
    Principal,
    Role,
    ServiceIdentity,
    require,
    require_fresh,
)
from spa.app.errors import ForbiddenError, StepUpRequiredError
from spa.app.identity import Pseudonyms

# Expected grants, typed out from the approved design table (not derived from MATRIX).
EXPECTED = {
    "ap_clerk": {"invoice.register", "invoice.read"},
    "ap_approver": {"case.read", "invoice.read", "hold.decide"},
    "assurance_analyst": {"case.read", "case.decide", "invoice.read", "investigation.request"},
    "compliance_reviewer": {
        "case.read",
        "screening.read",
        "screening.decide",
        "investigation.request",
    },
    "auditor": {"case.read", "invoice.read", "evidence.export"},
    # outbox.recover: R23 Q2 extension of the frozen matrix (replay and fail).
    "admin": {"audit.read", "membership.manage", "outbox.recover"},
}
MUTATIONS = {
    "case.decide",
    "invoice.register",
    "hold.decide",
    "screening.decide",
    "investigation.request",
    "membership.manage",
    "outbox.recover",
}
OID = UUID("20000000-0000-4000-8000-000000000001")
TID = UUID("10000000-0000-4000-8000-000000000001")


def principal(*roles: Role, step_up_at: datetime | None = None) -> Principal:
    return Principal(
        identity=HumanIdentity(OID, TID, "sid-1"),
        subject_pseudonym="s1:x",
        tenant_id=uuid4(),
        roles=frozenset(roles),
        step_up_at=step_up_at,
    )


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize("permission", list(Permission))
def test_every_role_and_permission_pair(role: Role, permission: Permission) -> None:
    allowed = permission.value in EXPECTED[role.value]
    assert (permission in MATRIX[role]) is allowed
    if allowed:
        require(principal(role), permission)
    else:
        with pytest.raises(ForbiddenError):
            require(principal(role), permission)


def test_the_matrix_covers_exactly_the_six_roles() -> None:
    assert {r.value for r in MATRIX} == set(EXPECTED)


def test_auditors_hold_no_mutation() -> None:
    assert not {p.value for p in MATRIX[Role.AUDITOR]} & MUTATIONS


def test_admin_alone_reads_no_business_data() -> None:
    assert {p.value for p in MATRIX[Role.ADMIN]} == {
        "audit.read",
        "membership.manage",
        "outbox.recover",
    }


def test_only_admin_recovers_background_work_and_it_needs_a_fresh_sign_in() -> None:
    assert [r for r in Role if Permission.OUTBOX_RECOVER in MATRIX[r]] == [Role.ADMIN]
    assert Permission.OUTBOX_RECOVER in SENSITIVE


def test_only_admin_reads_the_audit_log() -> None:
    assert [r for r in Role if Permission.AUDIT_READ in MATRIX[r]] == [Role.ADMIN]


def test_screening_read_and_decide_are_separate_and_only_decide_is_sensitive() -> None:
    assert Permission.SCREENING_READ not in SENSITIVE
    assert Permission.SCREENING_DECIDE in SENSITIVE


def test_member_roles_combine_as_a_union() -> None:
    combined = principal(Role.AP_CLERK, Role.ADMIN)
    require(combined, Permission.INVOICE_REGISTER)
    require(combined, Permission.AUDIT_READ)
    with pytest.raises(ForbiddenError):
        require(combined, Permission.CASE_READ)


def test_the_matrix_is_immutable() -> None:
    with pytest.raises(TypeError):
        MATRIX[Role.AUDITOR] = frozenset(Permission)  # type: ignore[index]


def test_identity_never_appears_in_repr() -> None:
    text = repr(principal(Role.ADMIN))
    assert str(OID) not in text and str(TID) not in text and "sid-1" not in text


def test_service_work_is_not_a_person() -> None:
    job = Principal(ServiceIdentity("daily"), "service:daily", uuid4(), frozenset())
    assert not isinstance(job.identity, HumanIdentity)


NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("step_up_at", "fresh"),
    [
        (None, False),
        (NOW - timedelta(minutes=15, seconds=1), False),
        (NOW - timedelta(minutes=15), True),
        (NOW, True),
        (NOW + timedelta(seconds=60), True),
        (NOW + timedelta(seconds=61), False),
    ],
)
def test_fresh_sign_in_window(step_up_at: datetime | None, fresh: bool) -> None:
    caller = principal(Role.ASSURANCE_ANALYST, step_up_at=step_up_at)
    if fresh:
        require_fresh(caller, NOW)
    else:
        with pytest.raises(StepUpRequiredError):
            require_fresh(caller, NOW)


def test_pseudonyms_are_stable_keyed_and_hide_the_subject() -> None:
    a = Pseudonyms(b"k" * 32)
    b = Pseudonyms(b"j" * 32)
    person = HumanIdentity(OID, TID, "sid-1")
    other_session = HumanIdentity(OID, TID, "sid-2")
    other_directory = HumanIdentity(OID, uuid4(), "sid-1")
    assert a.of(person) == a.of(other_session)  # per person, not per sign-in
    assert a.of(person) != b.of(person)
    assert a.of(person) != a.of(other_directory)
    value = a.of(person)
    assert value.startswith("s1:") and len(value) == 46
    assert str(OID) not in value and OID.hex not in value
    assert "k" * 32 not in repr(a)


def test_a_short_pseudonym_key_is_refused() -> None:
    with pytest.raises(ValueError):
        Pseudonyms(b"k" * 31)
