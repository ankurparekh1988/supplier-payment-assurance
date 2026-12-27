"""Score every captured fixture of one Dev Evaluation run set and write its summary.

Usage:
    python -m scripts.eval.summarize tests/fixtures/eval/dev/RUNSET

Writes ``summary.txt`` beside the fixtures, scored against the frozen set; CI replays it.
"""

import json
import sys
from pathlib import Path

from spa.eval.expectations import load
from spa.eval.report import render
from spa.eval.score import score


def summary(directory: Path) -> str:
    """The rendered summary of a run set's fixtures, in case order."""
    dev = load()
    fixtures = sorted(directory.glob("E*.json"))
    return render([score(json.loads(p.read_text(encoding="utf-8")), dev) for p in fixtures])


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
