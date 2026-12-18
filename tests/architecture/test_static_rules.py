from pathlib import Path

import pytest

from tests.architecture.static_rules import check

SRC = Path(__file__).resolve().parents[2] / "src"
METERED_SNIPPET = "from openai import AsyncAzureOpenAI\nc = AsyncAzureOpenAI()\n"


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, body in {"spa/__init__.py": "", **files}.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    return tmp_path


def test_real_source_has_no_violations() -> None:
    assert check(SRC) == []


@pytest.mark.parametrize(
    ("files", "rule"),
    [
        ({"spa/app/x.py": "import azure.storage.queue\n"}, "cloud SDK outside adapters"),
        ({"spa/api/x.py": "import openai as o\n"}, "cloud SDK outside adapters"),
        (
            {"spa/app/x.py": "import importlib\nimportlib.import_module('azure.identity')\n"},
            "cloud SDK outside adapters",
        ),
        ({"spa/domain/x.py": "from urllib import request\n"}, "I/O import in domain"),
        ({"spa/domain/x.py": "import asyncio\n"}, "I/O import in domain"),
        ({"spa/adapters/aoai.py": METERED_SNIPPET}, "metered client built outside metered.py"),
        (
            {"spa/agent/x.py": "import openai as o\nc = o.AzureOpenAI()\n"},
            "metered client built outside metered.py",
        ),
        # R11-01: an ordinary constructor alias must not hide the constructor.
        (
            {"spa/adapters/aoai.py": "from openai import AsyncAzureOpenAI as C\nc = C()\n"},
            "metered client built outside metered.py",
        ),
        # R11-01: an aliased import_module with a literal SDK name.
        (
            {"spa/app/x.py": "from importlib import import_module as im\nim('openai')\n"},
            "cloud SDK outside adapters",
        ),
        # R11-01: everyday filesystem access in the domain.
        ({"spa/domain/x.py": "import os\n"}, "I/O import in domain"),
        ({"spa/domain/x.py": "from pathlib import Path\n"}, "I/O import in domain"),
        ({"spa/domain/x.py": "data = open('f').read()\n"}, "file I/O in domain"),
    ],
)
def test_guard_rejects_violation(tmp_path: Path, files: dict[str, str], rule: str) -> None:
    violations = check(_tree(tmp_path, files))
    assert rule in {v.rule for v in violations}


def test_guard_allows_legal_patterns(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {
            "spa/adapters/metered.py": METERED_SNIPPET,
            "spa/adapters/queue.py": "import azure.storage.queue\n",
            "spa/domain/money.py": "from decimal import Decimal\n",
            # Domain may use pure stdlib, including zoneinfo for London dates.
            "spa/domain/dates.py": "from zoneinfo import ZoneInfo\nfrom datetime import date\n",
            # File I/O outside the domain is not this guard's concern.
            "spa/db/x.py": "import os\nopen('f')\n",
        },
    )
    assert check(root) == []


def test_aliased_constructor_is_allowed_in_metered_module(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {"spa/adapters/metered.py": "from openai import AsyncAzureOpenAI as C\nc = C()\n"},
    )
    assert check(root) == []


@pytest.mark.parametrize(
    "body",
    [
        'URL = "https://x.openai.azure.com/openai/v1/chat/completions"\n',
        'PATH = "contentsafety/text:shieldPrompt"\n',
        'f"{endpoint}/language/:analyze-text?api-version=2024-11-01"\n',
    ],
)
def test_ai_endpoint_literals_are_refused_outside_metered(tmp_path: Path, body: str) -> None:
    violations = check(_tree(tmp_path, {"spa/agent/x.py": body, "spa/adapters/other.py": body}))
    assert {(v.module, v.rule) for v in violations} == {
        ("spa.agent.x", "AI endpoint outside metered.py"),
        ("spa.adapters.other", "AI endpoint outside metered.py"),
    }


def test_ai_endpoint_literals_are_allowed_in_metered(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {"spa/adapters/metered.py": 'CHAT_PATH = "openai/v1/chat/completions"\n'},
    )
    assert check(root) == []
