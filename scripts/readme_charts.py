"""Draw the README's figures from the published evidence.

Usage: ``python -I scripts/readme_charts.py [--check]``

Reads ``docs/evidence/readme-figures.json``. Every figure there quotes its evidence page;
a quote that isn't verbatim in its page, or a number shown that no quote contains, is
refused. Writes light and dark SVGs
to ``docs/media/``. With ``--check`` it writes nothing and exits 1 if any chart differs
from what the evidence produces.
"""

import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs" / "evidence"
MEDIA = ROOT / "docs" / "media"
FIGURES = EVIDENCE / "readme-figures.json"

FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif"
# GitHub's surfaces and inks; the two series hues are validated for both surfaces
# (adjacent CVD and normal-vision separation, chroma, lightness). The lighter hue is
# under 3:1 on white, so every bar carries its value as text.
THEMES: dict[str, dict[str, str]] = {
    "light": {"surface": "#ffffff", "tile": "#f6f8fa", "text": "#1f2328", "muted": "#59636e",
              "grid": "#d1d9e0", "axis": "#afb8c1", "s1": "#257de0", "s2": "#f47230"},
    "dark": {"surface": "#0d1117", "tile": "#151b23", "text": "#f0f6fc", "muted": "#9198a1",
             "grid": "#3d444d", "axis": "#656c76", "s1": "#338ced", "s2": "#e76624"},
}  # fmt: skip
Theme = dict[str, str]


_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_DURATION = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(ms|s)\b")
Evidence = list[list[str]]


def _quotes(evidence: Evidence, problems: list[str]) -> str:
    """Return the figure's quotes joined, noting any not found verbatim in its page."""
    for source, quote in evidence:
        if quote not in (EVIDENCE / source).read_text(encoding="utf-8"):
            problems.append(f"{source}: quote not found: {quote!r}")
    return "\n".join(quote for _, quote in evidence)


def _numbers(s: str) -> set[float]:
    return {float(n.replace(",", "")) for n in _NUMBER.findall(s)}


def _shown(shown: str, quotes: str, aliases: dict[str, str], problems: list[str]) -> None:
    """Every number a chart shows must equal a number its quotes contain."""
    found = _numbers(quotes)
    for n in _NUMBER.findall(shown):
        want = float(aliases.get(n, n).replace(",", ""))
        if want not in found:
            problems.append(f"{shown!r}: {n} isn't in its evidence")


def load() -> dict[str, Any]:
    """Read the figures and refuse any the evidence doesn't substantiate.

    Each quote must appear verbatim in its page, and every number shown (a tile's
    value, labels and detail; a bar's seconds and note; a column's count) must equal a
    number in that figure's quotes. A duration matches in seconds or milliseconds.

    Returns:
        dict[str, Any]: The figures.
    """
    figures: dict[str, Any] = json.loads(FIGURES.read_text(encoding="utf-8"))
    problems: list[str] = []
    for tile in figures["stats"]:
        quotes = _quotes(tile["evidence"], problems)
        for field in ("value", "label", "label2", "detail"):
            _shown(tile[field], quotes, tile.get("shown_as", {}), problems)
    for stage in figures["stage_timings"]["stages"]:
        for value, note, evidence in zip(
            stage["values"], stage["notes"], stage["evidence"], strict=True
        ):
            quotes = _quotes(evidence, problems)
            durations = {
                float(n.replace(",", "")) / (1000 if unit == "ms" else 1)
                for n, unit in _DURATION.findall(quotes)
            }
            if value not in durations:
                problems.append(f"{stage['stage']}: {value} s isn't in its evidence")
            _shown(note, quotes, {}, problems)
    for column in figures["tests"]:
        if float(column["tests"]) not in _numbers(_quotes(column["evidence"], problems)):
            problems.append(f"{column['increment']}: {column['tests']} isn't in its evidence")
    if problems:
        raise SystemExit("figures not substantiated by their evidence:\n" + "\n".join(problems))
    return figures


def text(x: float, y: float, s: str, t: Theme, **kw: Any) -> str:
    size, weight = kw.get("size", 13), kw.get("weight", 400)
    anchor, fill = kw.get("anchor", "start"), t[kw.get("fill", "text")]
    return (
        f'<text x="{x:g}" y="{y:g}" font-size="{size}" font-weight="{weight}" '
        f'text-anchor="{anchor}" fill="{fill}">{escape(s)}</text>'
    )


def svg(w: int, h: int, title: str, t: Theme, body: list[str]) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="100%" '
        f'role="img" aria-label="{escape(title)}" font-family="{FONT}">\n'
        f"<title>{escape(title)}</title>\n"
        f'<rect width="{w}" height="{h}" rx="8" fill="{t["surface"]}"/>\n'
        + "\n".join(body)
        + "\n</svg>\n"
    )


def bar(x0: float, y: float, length: float, h: float, fill: str, tip: str, up: bool) -> str:
    """A bar square at its baseline with a 4px rounded data end."""
    r = min(4.0, length / 2, h / 2)
    if up:  # a column growing up from y (the baseline)
        top = y - length
        d = (f"M{x0:g},{y:g} V{top + r:g} Q{x0:g},{top:g} {x0 + r:g},{top:g} "
             f"H{x0 + h - r:g} Q{x0 + h:g},{top:g} {x0 + h:g},{top + r:g} V{y:g} Z")  # fmt: skip
    else:  # a bar growing right from x0
        end = x0 + length
        d = (f"M{x0:g},{y:g} H{end - r:g} Q{end:g},{y:g} {end:g},{y + r:g} "
             f"V{y + h - r:g} Q{end:g},{y + h:g} {end - r:g},{y + h:g} H{x0:g} Z")  # fmt: skip
    return f'<path d="{d}" fill="{fill}"><title>{escape(tip)}</title></path>'


def seconds(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".") + " s"


def stats(f: dict[str, Any], t: Theme) -> str:
    tiles = f["stats"]
    w, h, gap, pad = 1000, 156, 12, 12
    tw = (w - 2 * pad - gap * (len(tiles) - 1)) / len(tiles)
    body = []
    for i, s in enumerate(tiles):
        x = pad + i * (tw + gap)
        body += [
            f'<rect x="{x:g}" y="{pad}" width="{tw:g}" height="{h - 2 * pad}" rx="6" '
            f'fill="{t["tile"]}"/>',
            text(x + 16, 58, s["value"], t, size=30, weight=600),
            text(x + 16, 84, s["label"], t, size=13),
            text(x + 16, 101, s["label2"], t, size=13),
            text(x + 16, 126, s["detail"], t, size=11.5, fill="muted"),
        ]
    title = "; ".join(f"{s['value']} {s['label']} {s['label2']} ({s['detail']})" for s in tiles)
    return svg(w, h, title, t, body)


def stage_timings(f: dict[str, Any], t: Theme) -> str:
    st = f["stage_timings"]
    w, left, right, top = 900, 190, 70, 96
    bh, inner, group = 18, 2, 30
    scale_max = 7.0
    plot = w - left - right
    rows = len(st["stages"])
    h = top + rows * (2 * bh + inner) + (rows - 1) * group + 50

    def x(v: float) -> float:
        return left + v / scale_max * plot

    body = [
        text(24, 32, "Seconds per month version, for each step after download", t,
             size=15, weight=600),
        text(24, 52, "Staging and normalization: their transaction. Resolution: the whole job. "
             "Local PostgreSQL 16 on one laptop, not a hosted measurement", t, size=12,
             fill="muted"),
    ]  # fmt: skip
    lx = 24
    for i, name in enumerate(st["series"]):
        swatch = t[f"s{i + 1}"]
        body.append(f'<rect x="{lx}" y="66" width="12" height="12" rx="2" fill="{swatch}"/>')
        body.append(text(lx + 18, 76.5, name, t, size=12, fill="muted"))
        lx += 26 + int(len(name) * 6.3)
    plot_bottom = h - 34
    for tick in range(int(scale_max) + 1):
        body.append(f'<line x1="{x(tick):g}" y1="{top - 6}" x2="{x(tick):g}" y2="{plot_bottom:g}" '
                    f'stroke="{t["grid"]}" stroke-width="1"/>')  # fmt: skip
        body.append(text(x(tick), plot_bottom + 18, f"{tick} s", t, size=11.5, anchor="middle",
                         fill="muted"))  # fmt: skip
    body.append(f'<line x1="{left}" y1="{top - 6}" x2="{left}" y2="{plot_bottom:g}" '
                f'stroke="{t["axis"]}" stroke-width="1"/>')  # fmt: skip
    y = float(top)
    for stage in st["stages"]:
        body.append(text(left - 14, y + bh + 5, stage["stage"], t, size=13, anchor="end"))
        for i, v in enumerate(stage["values"]):
            tip = f"{stage['stage']}, {st['series'][i]}: {seconds(v)}"
            body.append(bar(left, y, x(v) - left, bh, t[f"s{i + 1}"], tip, up=False))
            label = seconds(v) + (f" ({stage['notes'][i]})" if stage["notes"][i] else "")
            body.append(text(x(v) + 6, y + 13.5, label, t, size=12))
            y += bh + inner
        y += group - inner
    title = "Seconds per month version, for each step, local PostgreSQL 16. " + "; ".join(
        f"{s['stage']}: " + ", ".join(
            f"{name} {seconds(v)}" for name, v in zip(st["series"], s["values"], strict=True)
        )
        for s in st["stages"]
    )  # fmt: skip
    return svg(w, h, title, t, body)


def tests(f: dict[str, Any], t: Theme) -> str:
    rows = f["tests"]
    w, h, left, right, top, bottom = 900, 300, 64, 24, 70, 52
    plot_w, plot_h = w - left - right, h - top - bottom
    top_value = 2000
    slot = plot_w / len(rows)
    cw = 24

    def y(v: float) -> float:
        return top + plot_h - v / top_value * plot_h

    body = [
        text(24, 32, "Automated tests passing in CI, by increment", t, size=15, weight=600),
        text(24, 52, "Every pull request runs all of them; none may be skipped", t, size=12,
             fill="muted"),
    ]  # fmt: skip
    for tick in range(0, top_value + 1, 500):
        stroke = t["axis"] if tick == 0 else t["grid"]
        body.append(f'<line x1="{left}" y1="{y(tick):g}" x2="{w - right}" y2="{y(tick):g}" '
                    f'stroke="{stroke}" stroke-width="1"/>')  # fmt: skip
        body.append(text(left - 10, y(tick) + 4, f"{tick:,}", t, size=11.5, anchor="end",
                         fill="muted"))  # fmt: skip
    for i, r in enumerate(rows):
        cx = left + slot * i + slot / 2
        tip = f"{r['increment']}: {r['tests']:,} tests"
        body.append(bar(cx - cw / 2, y(0), y(0) - y(r["tests"]), cw, t["s1"], tip, up=True))
        body.append(text(cx, h - bottom + 20, r["increment"], t, size=12, anchor="middle",
                         fill="muted"))  # fmt: skip
        if i in (0, len(rows) - 1):
            body.append(text(cx, y(r["tests"]) - 8, f"{r['tests']:,}", t, size=12.5,
                             weight=600, anchor="middle"))  # fmt: skip
    title = "Automated tests passing in CI, by increment: " + ", ".join(
        f"{r['increment']} {r['tests']:,}" for r in rows
    )
    return svg(w, h, title, t, body)


CHARTS: dict[str, Callable[[dict[str, Any], Theme], str]] = {
    "stats": stats,
    "stage-timings": stage_timings,
    "test-growth": tests,
}


def main(check: bool) -> int:
    figures = load()
    stale = []
    for name, draw in CHARTS.items():
        for mode, theme in THEMES.items():
            path = MEDIA / f"{name}-{mode}.svg"
            out = draw(figures, theme)
            if check:
                if not path.exists() or path.read_text(encoding="utf-8") != out:
                    stale.append(path.name)
            else:
                path.write_text(out, encoding="utf-8", newline="\n")
    if stale:
        print("out of date: " + ", ".join(stale))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main("--check" in sys.argv[1:]))
