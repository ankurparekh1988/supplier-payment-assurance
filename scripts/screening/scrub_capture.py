"""Scrub a Companies House capture before any of it is committed.

Usage:
    python -m scripts.screening.scrub_capture SOURCE_DIR TARGET_DIR

SOURCE_DIR is what ``python -m spa.screening ... --capture`` wrote during a local
development session (``index.json`` plus one body per exchange). The scrub keeps only
an allowlist of fields: kinds, counts, statuses, company types, roles, natures of
control, statements and dates. Every company number becomes a synthetic one, every
company and supplier name a numbered synthetic name keeping its legal form, every
officer or PSC a numbered synthetic person, with one synthetic birth month and
nationality only where the register gave them, every register id and appointment link a
numbered synthetic one (distinct where the real ones were), and every address that was
there one synthetic postcode. A corporate party keeps only its (synthetic) registration
number: legal form, authority and place are free text and dropped. Anything not on the
allowlist is dropped, so a field Companies House adds later never leaks through.
The requests in the index are rewritten to match, so the result replays offline.
"""

import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

FORMS = ("public limited company", "limited liability partnership", "limited", "ltd", "plc",
         "llp")  # fmt: skip
ADDRESS = {"postal_code": "ZZ1 1ZZ", "locality": "Synthetic Town"}
SEARCH_KEYS = ("kind", "total_results", "items_per_page", "start_index", "page_number")
ITEM_KEYS = ("kind", "company_status", "company_type", "date_of_creation", "date_of_cessation")
PROFILE_KEYS = ("company_status", "type", "date_of_creation", "date_of_cessation")
LIST_KEYS = ("kind", "total_results", "items_per_page", "start_index", "active_count",
             "resigned_count", "inactive_count", "ceased_count")  # fmt: skip
OFFICER_KEYS = ("officer_role", "appointed_on", "resigned_on")
PSC_KEYS = ("kind", "natures_of_control", "notified_on", "ceased_on", "ceased", "description")
STATEMENT_KEYS = ("kind", "statement", "notified_on", "ceased_on")
PERSON = {"date_of_birth": {"month": 1, "year": 1970}, "nationality": "Syntheticland"}


def _person(item: dict[str, Any], kept: dict[str, Any]) -> None:
    # Synthetic details only where the register gave real ones: absence is evidence too.
    kept.update({k: v for k, v in PERSON.items() if item.get(k)})


NOT_FOUND = {"errors": [{"error": "company-profile-not-found", "type": "ch:service"}]}


class Scrubber:
    """Consistent synthetic replacements for one capture."""

    def __init__(self) -> None:
        """Start with no replacements."""
        self.numbers: dict[str, str] = {}
        self.names: dict[str, str] = {}
        self.queries: dict[str, str] = {}
        self.people: dict[str, int] = {}
        self.refs: dict[str, str] = {}

    def number(self, real: str) -> str:
        """Return the synthetic number for a real one.

        Args:
            real (str): A company number.

        Returns:
            str: ``ZZ`` and six digits, the same for the same input.
        """
        return self.numbers.setdefault(real.upper(), f"ZZ{len(self.numbers) + 1:06d}")

    @staticmethod
    def _form(real: str) -> str:
        lowered = real.casefold().rstrip(". ")
        return next((f.upper() for f in FORMS if lowered.endswith(" " + f)), "LIMITED")

    def name(self, real: str) -> str:
        """Return the synthetic company name for a real one.

        Args:
            real (str): A registered name.

        Returns:
            str: ``SYNTHETIC COMPANY n`` and the original legal form.
        """
        key = re.sub(r"\W+", " ", real.casefold()).strip()
        if key not in self.names:
            self.names[key] = f"SYNTHETIC COMPANY {len(self.names) + 1} {self._form(real)}"
        return self.names[key]

    def query(self, real: str) -> str:
        """Return the synthetic supplier spelling for a searched one.

        Args:
            real (str): The spelling searched.

        Returns:
            str: ``Synthetic Supplier n`` and its legal form.
        """
        if real not in self.queries:
            form = self._form(real).title() if " " in real.strip() else "Ltd"
            self.queries[real] = f"Synthetic Supplier {len(self.queries) + 1} {form}"
        return self.queries[real]

    def person(self, real: str) -> int:
        """Return the synthetic person number for a real name.

        Args:
            real (str): An officer's or PSC's name.

        Returns:
            int: The same number for the same name.
        """
        key = re.sub(r"\W+", " ", real.casefold()).strip()
        return self.people.setdefault(key, len(self.people) + 1)

    def ref(self, real: object, prefix: str) -> str:
        """Return the synthetic register id for a real one.

        Args:
            real (object): An officer's or PSC's link.
            prefix (str): ``officer`` or ``psc``.

        Returns:
            str: ``syn-<prefix>-n``, the same for the same link.
        """
        return self.refs.setdefault(f"{prefix}:{real}", f"syn-{prefix}-{len(self.refs) + 1}")

    def _corporate(self, item: dict[str, Any], kept: dict[str, Any]) -> None:
        kept["name"] = self.name(str(item.get("name", "")))
        ident = item.get("identification")
        if isinstance(ident, dict):
            out = {}
            if isinstance(ident.get("registration_number"), str):
                out["registration_number"] = self.number(ident["registration_number"])
            kept["identification"] = out
        if isinstance(item.get("address"), dict):
            kept["address"] = dict(ADDRESS)

    def officers(self, number: str, body: dict[str, Any]) -> dict[str, Any]:
        """Scrub one page of a company's officers.

        Args:
            number (str): The synthetic company number.
            body (dict[str, Any]): The page.

        Returns:
            dict[str, Any]: Allowlisted fields and synthetic officers.
        """
        out = {k: body[k] for k in LIST_KEYS if k in body}
        items = []
        for item in body.get("items") or []:
            if not isinstance(item, dict):
                continue
            kept = {k: item[k] for k in OFFICER_KEYS if k in item}
            raw = item.get("links")
            links: dict[str, Any] = raw if isinstance(raw, dict) else {}
            out_links: dict[str, Any] = {}
            if isinstance(links.get("self"), str):
                appointment = self.ref(links["self"], "appt")
                out_links["self"] = f"/company/{number}/appointments/{appointment}"
            found = links.get("officer")
            if isinstance(found, dict) and isinstance(found.get("appointments"), str):
                ref = self.ref(found["appointments"], "officer")
                out_links["officer"] = {"appointments": f"/officers/{ref}/appointments"}
            kept["links"] = out_links
            if str(item.get("officer_role", "")).startswith("corporate"):
                self._corporate(item, kept)
            elif isinstance(item.get("name"), str):
                kept["name"] = f"SYNTHETIC, Officer {self.person(item['name'])}"
                _person(item, kept)
            items.append(kept)
        out["items"] = items
        return out

    def pscs(self, number: str, body: dict[str, Any]) -> dict[str, Any]:
        """Scrub one page of a company's persons with significant control.

        Args:
            number (str): The synthetic company number.
            body (dict[str, Any]): The page.

        Returns:
            dict[str, Any]: Allowlisted fields and synthetic people and companies.
        """
        out = {k: body[k] for k in LIST_KEYS if k in body}
        items = []
        for item in body.get("items") or []:
            if not isinstance(item, dict):
                continue
            kept = {k: item[k] for k in PSC_KEYS if k in item}
            kind = str(item.get("kind", ""))
            links = item.get("links")
            if isinstance(links, dict) and isinstance(links.get("self"), str):
                ref = self.ref(links["self"], "psc")
                path = "individual" if kind.startswith("individual") else "corporate-entity"
                kept["links"] = {
                    "self": f"/company/{number}/persons-with-significant-control/{path}/{ref}"
                }
            if kind.startswith("individual") and isinstance(item.get("name"), str):
                n = self.person(item["name"])
                kept["name"] = f"Synthetic Person {n}"
                if isinstance(item.get("name_elements"), dict):
                    kept["name_elements"] = {"forename": "Synthetic", "surname": f"Person {n}"}
                _person(item, kept)
            elif kind.startswith(("corporate", "legal-person")):
                self._corporate(item, kept)
            items.append(kept)
        out["items"] = items
        return out

    @staticmethod
    def statements(body: dict[str, Any]) -> dict[str, Any]:
        """Scrub one page of PSC statements (they name nobody).

        Args:
            body (dict[str, Any]): The page.

        Returns:
            dict[str, Any]: Allowlisted fields only.
        """
        out = {k: body[k] for k in LIST_KEYS if k in body}
        out["items"] = [
            {k: item[k] for k in STATEMENT_KEYS if k in item}
            for item in body.get("items") or []
            if isinstance(item, dict)
        ]
        return out

    def body(self, request: str, raw: dict[str, Any]) -> dict[str, Any]:
        """Scrub one answered body by what was asked for.

        Args:
            request (str): The captured request line.
            raw (dict[str, Any]): The body.

        Returns:
            dict[str, Any]: The scrubbed body.
        """
        path = urlsplit(request.split(" ", 1)[1]).path
        parts = path.strip("/").split("/")
        if parts[0] != "company":
            return self.search(raw)
        number = self.number(parts[1])
        tail = parts[2] if len(parts) > 2 else ""
        if tail == "officers":
            return self.officers(number, raw)
        if tail == "persons-with-significant-control":
            return self.pscs(number, raw)
        if tail == "persons-with-significant-control-statements":
            return self.statements(raw)
        return self.profile(raw)

    def search(self, body: dict[str, Any]) -> dict[str, Any]:
        """Scrub one search page.

        Args:
            body (dict[str, Any]): The page.

        Returns:
            dict[str, Any]: Allowlisted fields and synthetic items.
        """
        out = {k: body[k] for k in SEARCH_KEYS if k in body}
        items = []
        for item in body.get("items") or []:
            if not isinstance(item, dict):
                continue
            kept = {k: item[k] for k in ITEM_KEYS if k in item}
            if isinstance(item.get("company_number"), str):
                kept["company_number"] = self.number(item["company_number"])
            if isinstance(item.get("title"), str):
                kept["title"] = self.name(item["title"])
            kept["address"] = dict(ADDRESS)
            items.append(kept)
        out["items"] = items
        return out

    def profile(self, body: dict[str, Any]) -> dict[str, Any]:
        """Scrub one company profile.

        Args:
            body (dict[str, Any]): The profile.

        Returns:
            dict[str, Any]: Allowlisted fields, synthetic identity and address.
        """
        out = {k: body[k] for k in PROFILE_KEYS if k in body}
        out["company_number"] = self.number(str(body.get("company_number", "")))
        out["company_name"] = self.name(str(body.get("company_name", "")))
        out["registered_office_address"] = dict(ADDRESS)
        previous = []
        for entry in body.get("previous_company_names") or []:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                kept = {k: entry[k] for k in ("effective_from", "ceased_on") if k in entry}
                previous.append({"name": self.name(entry["name"]), **kept})
        if previous:
            out["previous_company_names"] = previous
        return out

    def request(self, request: str) -> str:
        """Rewrite one captured request line.

        Args:
            request (str): ``GET /path?query``.

        Returns:
            str: The same request with synthetic identifiers.
        """
        method, target = request.split(" ", 1)
        parts = urlsplit(target)
        if parts.path.startswith("/company/"):
            segments = parts.path.strip("/").split("/")
            segments[1] = self.number(segments[1])
            kept = f"?{parts.query}" if parts.query else ""
            return f"{method} /{'/'.join(segments)}{kept}"
        query = [(k, self.query(v) if k == "q" else v) for k, v in parse_qsl(parts.query)]
        return f"{method} {parts.path}?{urlencode(query)}"


def scrub(source: Path, target: Path) -> int:
    """Scrub every exchange of a capture into ``target``.

    Args:
        source (Path): The raw capture.
        target (Path): Where the scrubbed copy goes (created).

    Returns:
        int: The exchanges written.
    """
    scrubber = Scrubber()
    target.mkdir(parents=True, exist_ok=True)
    index = json.loads((source / "index.json").read_text("utf-8"))
    out: list[dict[str, object]] = []
    for entry in index:
        request, status = entry["request"], entry["status"]
        body: Any = {}
        if status == 200:
            raw = json.loads((source / entry["body"]).read_text("utf-8"))
            body = scrubber.body(request, raw)
        elif status == 404:
            body = NOT_FOUND
        name = f"{len(out) + 1:04d}.json"
        text = json.dumps(body, indent=2, ensure_ascii=False) + "\n"
        (target / name).write_text(text, encoding="utf-8", newline="\n")
        out.append({"request": scrubber.request(request), "status": status, "body": name})
    index_text = json.dumps(out, indent=2) + "\n"
    (target / "index.json").write_text(index_text, encoding="utf-8", newline="\n")
    return len(out)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    print(f"scrubbed {scrub(Path(sys.argv[1]), Path(sys.argv[2]))} exchanges")
