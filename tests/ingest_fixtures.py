"""Synthetic files in the Leeds layout. No real Leeds row or supplier name is used."""

from collections.abc import Sequence

from spa.adapters.councils.leeds import HEADER

MARKER = "Zyxwv Planted Supplier Marker"
"""A synthetic supplier name; tests assert it never reaches a log."""


def row(
    number: int,
    amount: str = "1250.00",
    beneficiary: str = MARKER,
    card: str = "No",
) -> list[str]:
    """One synthetic record in the pinned 15-column layout."""
    return [
        "E08000035",
        "Leeds City Council",
        "30/09/2026",
        "Synthetic Unit",
        "Synthetic Division",
        "Third Party Payments?",
        "Synthetic purpose",
        "40001",
        "02/09/2026",
        f"2609-{number:05d}",
        "0.00",
        amount,
        "R",
        beneficiary,
        card,
    ]


def csv_bytes(
    rows: Sequence[Sequence[str]],
    header: Sequence[str] = HEADER,
    encoding: str = "cp1252",
    bom: bool = False,
) -> bytes:
    """Render rows as CRLF CSV, quoting only where needed (as Leeds publishes)."""

    def cell(value: str) -> str:
        if any(c in value for c in ',"\r\n'):
            return '"' + value.replace('"', '""') + '"'
        return value

    lines = [",".join(cell(v) for v in header)] + [",".join(cell(v) for v in r) for r in rows]
    text = "\r\n".join(lines) + "\r\n"
    data = text.encode("utf-8" if encoding == "utf-8" else encoding)
    return (b"\xef\xbb\xbf" + data) if bom else data


def month(count: int, start: int = 1) -> bytes:
    """A synthetic month of ``count`` ordinary records."""
    return csv_bytes([row(n) for n in range(start, start + count)])
