"""AST guard for rules that an import graph can't express (architecture section 4).

import-linter sees static imports. This guard adds four checks over conventional
Python: stdlib and file I/O in the domain, cloud SDK imports outside adapters
(including literal ``import_module``/``__import__`` names), AI endpoint path literals
outside ``metered.py``, and *where* metered SDK clients are constructed, resolving
ordinary ``import ... as`` and ``from ... import ... as`` aliases. It is a static
convention check, not a security sandbox: deliberately obfuscated code (``getattr``
tricks, computed module names) is out of scope.
"""

import ast
from dataclasses import dataclass
from pathlib import Path

CLOUD_SDK_PREFIXES = ("azure", "openai")
DOMAIN_FORBIDDEN_PREFIXES = (
    # Network, process and database access.
    "socket",
    "ssl",
    "http",
    "urllib",
    "subprocess",
    "asyncio",
    "sqlite3",
    "smtplib",
    "ftplib",
    "requests",
    "httpx",
    "aiohttp",
    "sqlalchemy",
    "asyncpg",
    # Filesystem access.
    "os",
    "pathlib",
    "io",
    "shutil",
    "tempfile",
    "glob",
)
DOMAIN_FORBIDDEN_CALLS = frozenset({"open"})
METERED_CLIENT_NAMES = frozenset(
    {
        "AzureOpenAI",
        "AsyncAzureOpenAI",
        "OpenAI",
        "AsyncOpenAI",
        "DocumentIntelligenceClient",
        "DocumentAnalysisClient",
        "ContentSafetyClient",
        "TextAnalyticsClient",
    }
)
DYNAMIC_IMPORT_NAMES = frozenset({"import_module", "__import__"})
METERED_MODULE = "spa.adapters.metered"
# AI service paths: naming one is the first step to calling it, so only metered.py may.
AI_ENDPOINT_LITERALS = ("openai/v1", "text:shieldPrompt", "language/:analyze-text")


@dataclass(frozen=True)
class Violation:
    """One rule violation, reported as ``module:line rule``."""

    module: str
    line: int
    rule: str


def _module_name(root: Path, path: Path) -> str:
    return ".".join(path.relative_to(root).with_suffix("").parts).removesuffix(".__init__")


def _matches(name: str, prefixes: tuple[str, ...]) -> bool:
    return any(name == p or name.startswith(p + ".") for p in prefixes)


def _aliases(tree: ast.AST) -> dict[str, str]:
    """Map each locally bound name to the original name it was imported as.

    ``from openai import AsyncAzureOpenAI as Client`` maps ``Client`` to
    ``AsyncAzureOpenAI``; ``from importlib import import_module as im`` maps ``im``.
    """
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                aliases[alias.asname or alias.name] = alias.name
    return aliases


def _called_name(node: ast.Call, aliases: dict[str, str]) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return aliases.get(func.id, func.id)
    return ""


def _imported_names(node: ast.AST, aliases: dict[str, str]) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
        return [node.module]
    # import_module("x") / __import__("x") with a literal name, under any ordinary alias.
    if (
        isinstance(node, ast.Call)
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
        and _called_name(node, aliases) in DYNAMIC_IMPORT_NAMES
    ):
        return [node.args[0].value]
    return []


def check(src_root: Path) -> list[Violation]:
    """Return every static-rule violation under ``src_root``.

    Args:
        src_root (Path): Directory containing the ``spa`` package (the ``src`` folder).

    Returns:
        list[Violation]: Violations, empty when every rule holds.
    """
    violations: list[Violation] = []
    for path in sorted((src_root / "spa").rglob("*.py")):
        module = _module_name(src_root, path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases = _aliases(tree)
        in_adapters = module == "spa.adapters" or module.startswith("spa.adapters.")
        in_domain = module == "spa.domain" or module.startswith("spa.domain.")
        for node in ast.walk(tree):
            line = getattr(node, "lineno", 0)
            if (
                module != METERED_MODULE
                and isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and any(literal in node.value for literal in AI_ENDPOINT_LITERALS)
            ):
                violations.append(Violation(module, line, "AI endpoint outside metered.py"))
            for name in _imported_names(node, aliases):
                if not in_adapters and _matches(name, CLOUD_SDK_PREFIXES):
                    violations.append(Violation(module, line, "cloud SDK outside adapters"))
                if in_domain and _matches(name, DOMAIN_FORBIDDEN_PREFIXES):
                    violations.append(Violation(module, line, "I/O import in domain"))
            if not isinstance(node, ast.Call):
                continue
            called = _called_name(node, aliases)
            if called in METERED_CLIENT_NAMES and module != METERED_MODULE:
                violations.append(
                    Violation(module, line, "metered client built outside metered.py")
                )
            if in_domain and called in DOMAIN_FORBIDDEN_CALLS:
                violations.append(Violation(module, line, "file I/O in domain"))
    return violations
