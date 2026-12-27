"""Score every captured fixture of one Dev Evaluation run set and write its summary.

Usage:
    python -m scripts.eval.summarize tests/fixtures/eval/dev/RUNSET

Writes ``summary.txt`` beside the fixtures, scored against the frozen set; CI replays it.
Every frozen case appears: one without its ``E<n>.json`` is reported as not attempted.
"""

import json
import sys
from pathlib import Path

from spa.eval.expectations import load
from spa.eval.report import render
from spa.eval.score import Score, not_attempted, score


def summary(directory: Path) -> str:
    """The rendered summary of a run set: every frozen case, in case order.

    Raises:
        ValueError: For a fixture filed under another case's name.
    """
    dev = load()
    scores: list[Score] = []
    for name, case in sorted(dev.cases.items()):
        path = directory / f"{name}.json"
        if not path.exists():
            scores.append(not_attempted(case))
            continue
        fixture = json.loads(path.read_text(encoding="utf-8"))
        if fixture.get("case") != name:
            raise ValueError(f"{path.name} holds another case")
        scores.append(score(fixture, dev))
    return render(scores)


def main(argv: list[str] | None = None) -> int:
    """Write the summary; print it.

    Returns:
        int: 0, or 2 when the directory holds no fixture.
    """
    [where] = argv if argv is not None else sys.argv[1:]
    directory = Path(where)
    if not any(directory.glob("E*.json")):
        print(f"no fixtures in {directory}", file=sys.stderr)
        return 2
    text = summary(directory)
    (directory / "summary.txt").write_text(text, encoding="utf-8", newline="\n")
    print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
