"""UK Sanctions List entries, direct name screening and list activation (SPA-17, SPA-18).

Names are scored with rule ``screen-name/2``: the ``screen-name/1`` normalisation
(:mod:`spa.domain.screening`), then ``token_set_ratio``, except that when either name
is a single word the whole strings are compared with ``ratio``, so a word contained in
a longer name doesn't score 100. It qualifies at 85. Every kind of designation is
screened. A qualifying name is a Possible hit; it is Strong when an identifier agrees
as well. A company (the supplier, or a corporate officer or PSC) agrees only with a
listed entity: its number matching a listed registration number, or its postcode a
listed postcode. A person (an officer or PSC) agrees only with a listed individual: a
reported birth month and year matching a listed one, or a reported nationality a listed
one. Disagreement never weakens a hit, and a missing identifier is never evidence of
anything.
"""

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Final, NamedTuple

from rapidfuzz import fuzz, process

from spa.domain import screening
from spa.domain.screening import THRESHOLD, canonical_number, normalise

RULE: Final = "screen-name/2"
EXPECTED_FINGERPRINT: Final = "621d87df2b0324a9630930076d4212252698338544a624dc6f259ff4acc5f291"


def _single(form: str) -> bool:
    return " " not in form


def score(left: str, right: str) -> float:
    """Score two published names under ``screen-name/2``.

    Args:
        left (str): One name.
        right (str): The other.

    Returns:
        float: 0 to 100.
    """
    a, b = normalise(left), normalise(right)
    return float(fuzz.ratio(a, b) if _single(a) or _single(b) else fuzz.token_set_ratio(a, b))


def fingerprint() -> str:
    """Return the fingerprint of the sanctions rule as it runs here.

    Returns:
        str: SHA-256, hex, over the company rule's fingerprint and this rule's scorer.
    """
    spec = {
        "rule": RULE,
        "normalisation": screening.fingerprint(),
        "scorer": "one word on either side: rapidfuzz.fuzz.ratio; "
        "otherwise rapidfuzz.fuzz.token_set_ratio",
        "threshold": THRESHOLD,
        "unicode": unicodedata.unidata_version,
    }
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


class EntryKind(StrEnum):
    """What a designation is."""

    INDIVIDUAL = "INDIVIDUAL"
    ENTITY = "ENTITY"
    SHIP = "SHIP"


@dataclass(frozen=True, slots=True)
class Entry:
    """One designation in a dated list, as published.

    Attributes:
        unique_id (str): The list's Unique ID.
        kind (EntryKind): Individual, entity or ship.
        regime (str): The sanctions regime.
        designated_on (date | None): Date Designated; None when absent or unreadable.
        names (tuple[str, ...]): Every published name, Latin and non-Latin.
        registration_numbers (tuple[str, ...]): Business registration numbers.
        postcodes (tuple[str, ...]): Address postcodes.
        birth_months (tuple[str, ...]): ``YYYY-MM`` from birth dates whose month is given.
        nationalities (tuple[str, ...]): Listed nationalities.
    """

    unique_id: str
    kind: EntryKind
    regime: str
    designated_on: date | None
    names: tuple[str, ...]
    registration_numbers: tuple[str, ...] = ()
    postcodes: tuple[str, ...] = ()
    birth_months: tuple[str, ...] = ()
    nationalities: tuple[str, ...] = ()


class Corroboration(StrEnum):
    """An identifier that agrees with the listed one."""

    COMPANY_NUMBER = "COMPANY_NUMBER"
    POSTCODE = "POSTCODE"
    BIRTH_MONTH = "BIRTH_MONTH"
    NATIONALITY = "NATIONALITY"


class Agreement(NamedTuple):
    """One identifier on which a subject and a listed designation agree.

    Attributes:
        kind (Corroboration): Which identifier.
        value (str): The agreeing value, in its compared form.
    """

    kind: Corroboration
    value: str


class HitResult(StrEnum):
    """How strong one hit is."""

    STRONG = "STRONG"
    POSSIBLE = "POSSIBLE"


class Result(StrEnum):
    """A supplier's overall screening result."""

    STRONG = "STRONG"
    POSSIBLE = "POSSIBLE"
    NOT_SCREENED = "NOT_SCREENED"
    NO_MATCH = "NO_MATCH"


SUPPLIER: Final = "SUPPLIER"
"""The subject kind of direct screening."""
OFFICER: Final = "OFFICER"
"""An active officer of the supplier's linked company."""
PSC: Final = "PSC"
"""An active person with significant control of the supplier's linked company."""


@dataclass(frozen=True, slots=True)
class Relationship:
    """How a related subject stands to the supplier's company, as the register reports it.

    Attributes:
        role (str): The officer role or PSC kind.
        band (tuple[str, ...]): The PSC's natures of control, where reported.
        source_date (date | None): Appointed or notified on, where reported.
    """

    role: str
    band: tuple[str, ...] = ()
    source_date: date | None = None


@dataclass(frozen=True, slots=True)
class Subject:
    """Whoever is screened, with the identifiers that can corroborate a hit.

    Attributes:
        key (str): Stable key within the supplier (the supplier id for itself).
        forms (tuple[str, ...]): Every published spelling.
        company_number (str | None): A company's number.
        postcode (str | None): A company's postcode.
        kind (str): ``SUPPLIER``, ``OFFICER`` or ``PSC``.
        person (bool): A person rather than a company.
        birth_month (str | None): A person's reported ``YYYY-MM``.
        nationality (str | None): A person's reported nationality.
        relationship (Relationship | None): An officer's or PSC's standing.
    """

    key: str
    forms: tuple[str, ...]
    company_number: str | None = None
    postcode: str | None = None
    kind: str = SUPPLIER
    person: bool = False
    birth_month: str | None = None
    nationality: str | None = None
    relationship: Relationship | None = None


@dataclass(frozen=True, slots=True)
class Hit:
    """One qualifying entry for one subject: its best-scoring pair of names.

    Attributes:
        entry (Entry): The listed designation.
        subject_form (str): The subject's spelling.
        matched_form (str): The listed name it matched.
        score (float): 85 to 100.
        agreed (tuple[Agreement, ...]): The identifiers that agree and their values, sorted.
        subject_kind (str): ``SUPPLIER``, ``OFFICER`` or ``PSC``.
        subject_key (str): The subject within the supplier.
        relationship (Relationship | None): A related subject's standing.
    """

    entry: Entry
    subject_form: str
    matched_form: str
    score: float
    agreed: tuple[Agreement, ...] = ()
    subject_kind: str = SUPPLIER
    subject_key: str = ""
    relationship: Relationship | None = None

    @property
    def corroboration(self) -> tuple[Corroboration, ...]:
        """Return which identifiers agree.

        Returns:
            tuple[Corroboration, ...]: Sorted, without repeats.
        """
        return tuple(sorted({a.kind for a in self.agreed}))

    @property
    def result(self) -> HitResult:
        """Strong with any agreeing identifier, else Possible.

        Returns:
            HitResult: The hit's strength.
        """
        return HitResult.STRONG if self.corroboration else HitResult.POSSIBLE

    def digest(self) -> str:
        """Return the evidence digest: what a reviewer would see change.

        Returns:
            str: SHA-256, hex, of the hit and the entry facts it rests on.
        """
        evidence: dict[str, object] = {
            "rule": RULE,
            "unique_id": self.entry.unique_id,
            "kind": self.entry.kind.value,
            "regime": self.entry.regime,
            "designated_on": self.entry.designated_on.isoformat()
            if self.entry.designated_on
            else None,
            "subject_form": self.subject_form,
            "matched_form": self.matched_form,
            "score": round(self.score, 2),
            "agreed": [[a.kind.value, a.value] for a in self.agreed],
        }
        # Added only for related subjects, so a supplier hit's digest stays as it was.
        if self.subject_kind != SUPPLIER:
            evidence["subject"] = [self.subject_kind, self.subject_key]
        if self.relationship is not None:
            r = self.relationship
            evidence["relationship"] = [
                r.role,
                list(r.band),
                r.source_date.isoformat() if r.source_date else None,
            ]
        payload = json.dumps(evidence, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


_POSTCODE = re.compile(r"^[A-Z0-9]{5,8}$")


def registration_key(value: str) -> str | None:
    """Return a registration number in the form a company number is compared in.

    Spaces and punctuation are dropped; what remains must be a canonical company number.

    Args:
        value (str): As published.

    Returns:
        str | None: The canonical number, or None when it can't be one.
    """
    return canonical_number(re.sub(r"[^A-Za-z0-9]", "", value))


def postcode_key(value: str) -> str | None:
    """Return a postcode for comparison: upper case, without spaces.

    Args:
        value (str): As published.

    Returns:
        str | None: The key, or None when nothing usable is left.
    """
    key = re.sub(r"\s+", "", value).upper()
    return key if _POSTCODE.match(key) else None


def nationality_key(value: str) -> str:
    """Return a nationality for comparison: case-folded, single-spaced.

    Args:
        value (str): As reported or published.

    Returns:
        str: The key; empty when nothing is left.
    """
    return " ".join(value.casefold().split())


def corroborate(subject: Subject, entry: Entry) -> tuple[Agreement, ...]:
    """Return the identifiers on which a subject and a listed designation agree.

    A company agrees only with a listed entity, a person only with a listed individual;
    a ship is never corroborated.

    Args:
        subject (Subject): The subject.
        entry (Entry): The entry.

    Returns:
        tuple[Agreement, ...]: Sorted; empty when none agrees or none is known.
    """
    found: list[Agreement] = []
    if subject.person:
        if entry.kind is not EntryKind.INDIVIDUAL:
            return ()
        if subject.birth_month and subject.birth_month in entry.birth_months:
            found.append(Agreement(Corroboration.BIRTH_MONTH, subject.birth_month))
        nationality = nationality_key(subject.nationality or "")
        if nationality and nationality in {nationality_key(n) for n in entry.nationalities}:
            found.append(Agreement(Corroboration.NATIONALITY, nationality))
        return tuple(sorted(found))
    if entry.kind is not EntryKind.ENTITY:
        return ()
    number = canonical_number(subject.company_number or "")
    if number and number in {registration_key(n) for n in entry.registration_numbers}:
        found.append(Agreement(Corroboration.COMPANY_NUMBER, number))
    postcode = postcode_key(subject.postcode or "")
    if postcode and postcode in {postcode_key(p) for p in entry.postcodes}:
        found.append(Agreement(Corroboration.POSTCODE, postcode))
    return tuple(sorted(found))


class Index:
    """Every listed name, normalised once, for scoring many subjects against one list."""

    def __init__(self, entries: Sequence[Entry]) -> None:
        """Normalise each entry's names; names that normalise to nothing are skipped.

        Args:
            entries (Sequence[Entry]): The list's entries.
        """
        self._forms: list[str] = []
        self._owners: list[tuple[int, str]] = []
        self._entries = list(entries)
        for position, entry in enumerate(self._entries):
            for name in entry.names:
                form = normalise(name)
                if form:
                    self._forms.append(form)
                    self._owners.append((position, name))
        # A single word is compared whole, so the forms are kept apart by word count.
        self._singles = [i for i, f in enumerate(self._forms) if _single(f)]
        self._multis = [i for i, f in enumerate(self._forms) if not _single(f)]

    def screen(self, subject: Subject) -> list[Hit]:
        """Return the subject's hits: one per qualifying entry, its best pair of names.

        Scores equal :func:`score` for the same pair. Ties keep the subject's first
        spelling and the entry's first name.

        Args:
            subject (Subject): The subject.

        Returns:
            list[Hit]: By Unique ID.
        """
        best: dict[int, tuple[float, str, str]] = {}
        for spelling in subject.forms:
            query = normalise(spelling)
            if not query:
                continue
            groups = (
                [(self._singles + self._multis, fuzz.ratio)] if _single(query)
                else [(self._singles, fuzz.ratio), (self._multis, fuzz.token_set_ratio)]
            )  # fmt: skip
            found: list[tuple[float, int]] = []
            for indexes, scorer in groups:
                choices = [self._forms[i] for i in indexes]
                for _, value, at in process.extract(
                    query, choices, scorer=scorer, processor=None, score_cutoff=THRESHOLD,
                    limit=None,
                ):  # fmt: skip
                    found.append((float(value), indexes[at]))
            for value, at in sorted(found, key=lambda m: (-m[0], m[1])):
                position, name = self._owners[at]
                held = best.get(position)
                if held is None or value > held[0]:
                    best[position] = (float(value), spelling, name)
        hits = [
            Hit(self._entries[p], s, n, v, corroborate(subject, self._entries[p]),
                subject.kind, subject.key, subject.relationship)
            for p, (v, s, n) in best.items()
        ]  # fmt: skip
        return sorted(hits, key=lambda h: h.entry.unique_id)


def overall(hits: Iterable[Hit], incomplete: bool) -> Result:
    """Return the overall result under the shared result contract.

    Args:
        hits (Iterable[Hit]): Every hit, from every check.
        incomplete (bool): Any applicable check (or release-level block) not screened.

    Returns:
        Result: Strong, else Possible, else Not screened, else No match.
    """
    results = {h.result for h in hits}
    if HitResult.STRONG in results:
        return Result.STRONG
    if HitResult.POSSIBLE in results:
        return Result.POSSIBLE
    return Result.NOT_SCREENED if incomplete else Result.NO_MATCH


def case_key(supplier: str, subject_kind: str, subject_key: str, unique_id: str) -> str:
    """Return the case key: one case per supplier, subject and listed entry.

    Args:
        supplier (str): The supplier id.
        subject_kind (str): ``SUPPLIER``, or later an officer or PSC.
        subject_key (str): The subject within the supplier.
        unique_id (str): The entry's Unique ID.

    Returns:
        str: SHA-256, hex, of the length-prefixed parts.
    """
    parts = (supplier, subject_kind, subject_key, unique_id)
    encoded = "".join(f"{len(p)}:{p}" for p in parts).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class Action(StrEnum):
    """What a list load does."""

    NOOP = "NOOP"  # the active list's own file again, validated again
    REFUSED_STALE = "REFUSED_STALE"  # not later than the last version: no attempt row
    FAILED = "FAILED"  # a failed attempt: screening stops on LIST_INVALID
    REACTIVATED = "REACTIVATED"  # the last version's own file, validated again
    ACTIVATED = "ACTIVATED"  # a new version


@dataclass(frozen=True, slots=True)
class LoadState:
    """What the list tables say before a load, read inside its transaction.

    Attributes:
        latest_sha256 (str | None): The latest attempt's file.
        latest_succeeded (bool): Whether the latest attempt succeeded.
        version_sha256 (str | None): The last successful version's file.
        version_date (date | None): The last successful version's DateGenerated.
    """

    latest_sha256: str | None = None
    latest_succeeded: bool = False
    version_sha256: str | None = None
    version_date: date | None = None


def decide(state: LoadState, sha256: str, generated: date | None, valid: bool) -> Action:
    """Decide a load: no rollback, and an old success never masks a newer failure.

    Only a replay that validates is a no-op; the active file failing is a failed attempt.

    Args:
        state (LoadState): The tables before the load.
        sha256 (str): The file's digest.
        generated (date | None): Its DateGenerated, when readable.
        valid (bool): Whether it validated.

    Returns:
        Action: What to write.
    """
    if valid and state.latest_succeeded and sha256 == state.latest_sha256:
        return Action.NOOP
    if sha256 == state.version_sha256:
        return Action.REACTIVATED if valid else Action.FAILED
    if generated is not None and state.version_date is not None and generated <= state.version_date:
        return Action.REFUSED_STALE
    return Action.ACTIVATED if valid else Action.FAILED
