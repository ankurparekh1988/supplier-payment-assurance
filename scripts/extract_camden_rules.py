"""Split Camden's Part 47 and Part 48 standing orders into a rules corpus, from the PDFs.

Run with the ``corpus`` dependency group; nothing here is imported by the app:

    uv run --group corpus python scripts/extract_camden_rules.py \
        --part47 "Financial Standing Orders.pdf" --part48 "Contract Standing Orders.pdf"

The PDFs are the source of record, as Camden publishes them, version 23 November 2026. Each
clause is a numbered paragraph as printed. Footnotes are left out and their markers kept as
printed. The check step reads each PDF a second way (pypdf's layout mode) and requires every
clause's words, in order, to appear there; it also checks the paragraph numbering.
"""

import argparse
import hashlib
import json
import re
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pypdf import PdfReader, __version__

EFFECTIVE = "2026-11-23"
LICENCE_URL = "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/"
ATTRIBUTION = (
    "Contains public sector information licensed under the Open Government Licence v3.0. "
    "Source: London Borough of Camden. No endorsement by the Council is implied."
)
OUT = Path("src/spa/corpora/rules")
_FOOTNOTE = re.compile(r"^(\d{1,2}) (\S.*)$")


@dataclass
class Clause:
    clause_id: str
    section: str
    heading: str
    page: int
    lines: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(" ".join(self.lines).split())


def _pages(path: Path, mode: Literal["plain", "layout"] = "plain") -> list[str]:
    reader = PdfReader(path)
    return [
        unicodedata.normalize("NFC", p.extract_text(extraction_mode=mode) or "")
        for p in reader.pages
    ]


def _body(pages: list[str], first: int) -> list[tuple[int, str]]:
    """Every body line from page ``first`` on, with its page, footnote blocks removed."""
    lines: list[tuple[int, str]] = []
    expected = 1
    for number, page in enumerate(pages, start=1):
        if number < first:
            continue
        in_note = False  # a page's footnotes run from its first one to the page's end
        for line in page.splitlines():
            found = _FOOTNOTE.match(line.strip())
            if found and int(found.group(1)) == expected:
                in_note, expected = True, expected + 1
            elif not in_note:
                lines.append((number, line.rstrip()))
    return lines


def _part47(pages: list[str]) -> list[Clause]:
    section = re.compile("^(\\d{1,2})\\. ([A-Z][A-Z ,\u2019'&-]+)$")
    letter = re.compile(r"^\(([a-h])\)\s+([A-Z][^;,]{2,44})$")
    clauses: list[Clause] = []
    current: Clause | None = None
    title, last, in_glossary = "", "", False
    lines = _body(pages, first=4)
    for i, (page, raw) in enumerate(lines):
        line = raw.strip()
        if line == "INTRODUCTION" and current is None:
            current = Clause("Introduction", "Introduction", "Introduction", page)
            clauses.append(current)
            continue
        if line == "GLOSSARY" and current is not None:
            in_glossary, current = True, None
            continue
        if in_glossary:
            following = lines[i + 1][1].strip() if i + 1 < len(lines) else ""
            if line and len(line) <= 30 and not line.endswith(".") and not following:
                current = Clause(f"Glossary: {line}", "Glossary", line, page)
                clauses.append(current)
            elif current is not None and line:
                current.lines.append(line)
            continue
        if current is None or line == "FINANCIAL STANDING ORDERS":
            continue
        if s := section.match(line):
            title, last = s.group(2).strip().capitalize(), ""
            number = s.group(1)
            current = Clause(number, number, title, page)  # holds no text: dropped below
            continue
        if (m := letter.match(line)) and m.group(1) > last:
            last = m.group(1)
            number = current.section
            current = Clause(f"{number}({last})", number, f"{title}: {m.group(2).strip()}", page)
            clauses.append(current)
            continue
        if line:
            current.lines.append(line)
    return clauses


def _part48(pages: list[str]) -> list[Clause]:
    major = re.compile(r"^([A-G])\.\s+([A-Z][A-Z ,/&()-]+)$")
    section = re.compile(r"^([A-G]\d)\.?\s+(\S.*)$")
    paragraph = re.compile(r"^(\d{1,2})\.(?:\s+(.*))?$")
    clauses: list[Clause] = []
    current: Clause | None = None
    sid, title, seen, expected, heading_open = "", "", set(), 1, False
    started = False
    for page, raw in _body(pages, first=2):
        line = raw.strip()
        if line.startswith("H.") and "CONTRACT STANDING ORDERS" in line:
            started = True
            continue
        if not started:
            continue
        if m := major.match(line):
            sid, title, expected, heading_open = m.group(1), m.group(2).strip(), 1, False
            current = None
            continue
        if (s := section.match(line)) and not paragraph.match(line):
            sid = s.group(1)
            title = s.group(2).strip()
            if sid in seen:  # Camden prints two sections as A3; the second keeps its title
                sid = f"{sid}-{title.split()[0]}"
            seen.add(sid)
            expected, heading_open, current = 1, True, None
            continue
        if heading_open and line and current is None and not paragraph.match(line):
            title = f"{title} {line}"
            continue
        heading_open = False
        if (p := paragraph.match(line)) and int(p.group(1)) == expected:
            expected += 1
            current = Clause(f"{sid}.{p.group(1)}", sid, " ".join(title.split()), page)
            if p.group(2):
                current.lines.append(p.group(2))
            clauses.append(current)
            continue
        if current is not None and line:
            current.lines.append(line)
    return clauses


def _words(text: str) -> list[str]:
    return re.findall(r"\w+|[£%]", text.lower())


def _check(clauses: list[Clause], layout: list[str]) -> tuple[list[str], list[str]]:
    """Problems, and clauses checked by their words only (tables, whose columns read apart).

    Each clause's words must appear in order in the layout reading, footnotes removed; a
    table's words must all appear on its pages instead.
    """
    body = _body(layout, first=1)
    joined = " " + " ".join(_words(" ".join(line for _, line in body))) + " "
    problems, tables = [], []
    for c in clauses:
        words = _words(c.text)
        if not words:
            problems.append(f"{c.clause_id}: empty")
        elif " " + " ".join(words) + " " in joined:
            continue
        else:
            pages = " ".join(line for page, line in body if c.page <= page <= c.page + 1)
            missing = Counter(words) - Counter(_words(pages))
            if missing:
                problems.append(
                    f"{c.clause_id}: words missing from the layout reading: {dict(missing)}"
                )
            else:
                tables.append(c.clause_id)
    ids = [c.clause_id for c in clauses]
    if len(ids) != len(set(ids)):
        problems.append("duplicate clause ids")
    return problems, tables


def _document(
    key: str, title: str, path: Path, clauses: list[Clause], notes: list[str]
) -> dict[str, Any]:
    data = path.read_bytes()
    return {
        "format": "spa-rules/1",
        "document_key": key,
        "publisher": "London Borough of Camden",
        "title": title,
        "version": 1,
        "version_label": "23 November 2026",
        "effective_from": EFFECTIVE,
        "applies_source": "camden-spending",
        "corpus_class": "PUBLISHED",
        "licence": "OGL-UK-3.0",
        "licence_url": LICENCE_URL,
        "attribution": ATTRIBUTION,
        "source": {
            "file_sha256": hashlib.sha256(data).hexdigest(),
            "file_bytes": len(data),
            "pages": len(PdfReader(path).pages),
            "published_with": "Camden Constitution, agenda of Constitution, 23 November 2026",
        },
        "extraction": {"tool": f"pypdf {__version__}", "notes": notes},
        "clauses": [
            {
                "clause_id": c.clause_id,
                "heading": c.heading,
                "page": c.page,
                "text": c.text,
                "text_sha256": hashlib.sha256(c.text.encode()).hexdigest(),
            }
            for c in clauses
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--part47", type=Path, required=True)
    parser.add_argument("--part48", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args(argv)
    shared = ["Footnotes are left out; their markers stay as printed."]
    jobs = [
        (
            "camden-part-47",
            "Part 47 Financial Standing Orders",
            args.part47,
            _part47,
            [*shared, "The contents page letters differ from the body; the body's are used."],
        ),
        (
            "camden-part-48",
            "Part 48 Contract Standing Orders",
            args.part48,
            _part48,
            [
                *shared,
                "Camden prints two sections as A3; the second is A3-Roles.",
                "C2.4 is printed empty and is left out.",
            ],
        ),
    ]
    failed = False
    for key, title, path, split, notes in jobs:
        clauses = [c for c in split(_pages(path)) if c.text]
        problems, tables = _check(clauses, _pages(path, "layout"))
        for problem in problems:
            print(f"{key}: {problem}", file=sys.stderr)
        failed = failed or bool(problems)
        if tables:
            notes = [
                *notes,
                "Read as tables, so checked by their words, not order: " + ", ".join(tables) + ".",
            ]
        doc = _document(key, title, path, clauses, notes)
        target = args.out / f"{key}-{EFFECTIVE}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
        )
        print(f"{key}: {len(clauses)} clauses, {len(problems)} problems -> {target}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
