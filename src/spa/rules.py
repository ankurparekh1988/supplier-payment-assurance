"""Procedure rules: load the corpus, index it, and measure retrieval, as the worker.

Run one of::

    python -m spa.rules load
    python -m spa.rules index --max-usd 0.01 [--ai-auth entra-cli|entra-mi]
    python -m spa.rules benchmark --report PATH
    python -m spa.rules export-embeddings --file PATH
    python -m spa.rules import-embeddings --file PATH

``load`` inserts every corpus file under ``spa/corpora/rules`` that isn't loaded yet; a
version already loaded from another file is refused. ``index`` embeds every clause, topic
query and benchmark question that has no stored embedding, in calls whose reserved
maximum stays within ``--max-usd``, each under the ``retrieval_index`` spending purpose of
the month's budget. It stops at the first refusal and stores nothing from a refused call.
``benchmark`` runs the frozen questions through keyword and hybrid ranking on the stored
rows, tunes hybrid on the development questions only, decides on the held-out questions
and writes the report, with each query's latency. ``export-embeddings`` writes the stored
embeddings to a replay file (hashes, model and vectors only: no clause text); ``import``
loads one into a disposable database, so CI can replay the benchmark without a model call.

Exit status: 0 when the command ran; 1 on a refusal or failure; 2 on bad arguments.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any, Final

from spa.adapters.azure_identity import cli_identity, managed_identity
from spa.adapters.metered import AzureAiConfig, azure_clients
from spa.app.ai import AiOperation, Attempt, Embeddings, Refusal
from spa.app.prices import PRICE_VERSION, max_cost
from spa.app.spend import DirectScope, Ledger, LedgerGate, spend_scope
from spa.db.engine import identity_engine, require_identity
from spa.db.rules import (
    EMBEDDING_MODEL,
    Pending,
    export_embeddings,
    import_embeddings,
    load_document,
    pending_clauses,
    pending_queries,
    rank,
    store_embeddings,
)
from spa.domain.ledger import to_micro
from spa.domain.rules import (
    METHODS,
    TOPICS,
    Benchmark,
    Method,
    Score,
    decide,
    load_benchmark,
    parse_document,
    score,
    tune,
)
from spa.main import ledger_stores, log_to_stderr
from spa.settings import AiSettings, DatabaseJobSettings, LedgerSettings

logger = logging.getLogger("spa.rules")

PURPOSE: Final = "retrieval_index"
"""The month budget's direct purpose every indexing call spends under."""
BENCHMARK_FILE: Final = "camden-benchmark.json"
INPUTS_PER_CALL: Final = 2_048

Embed = Callable[[Sequence[str]], Awaitable[Embeddings | Refusal]]


def batches(texts: Sequence[str], limit_micro: int) -> list[list[int]]:
    """Split texts, in order, into calls whose reserved maximum is within ``limit_micro``.

    The ledger reserves an embeddings call by its input bytes, which bound its tokens, so
    a call that fits here can never cost more than the limit.

    Args:
        texts (Sequence[str]): The inputs, in order.
        limit_micro (int): Each call's largest reservation, in micro-USD.

    Returns:
        list[list[int]]: Each call's input indexes.

    Raises:
        ValueError: If one input alone would exceed the limit.
    """
    found: list[list[int]] = []
    current: list[int] = []
    for i, value in enumerate(texts):
        trial = [*current, i]
        if len(trial) > INPUTS_PER_CALL or _reserved([texts[j] for j in trial]) > limit_micro:
            if not current:
                raise ValueError("one input exceeds the per-call limit")
            found.append(current)
            trial = [i]
            if _reserved([value]) > limit_micro:
                raise ValueError("one input exceeds the per-call limit")
        current = trial
    if current:
        found.append(current)
    return found


def _reserved(inputs: Sequence[str]) -> int:
    body = json.dumps({"input": list(inputs)}).encode()
    return max_cost(Attempt(AiOperation.EMBEDDINGS, body), PRICE_VERSION)


async def index(
    connection_factory: Callable[[], Any],
    embed: Embed,
    queries: Sequence[str],
    limit_micro: int,
) -> dict[str, int]:
    """Embed and store what has no embedding yet, one bounded call at a time.

    Args:
        connection_factory (Callable[[], Any]): Opens a worker transaction.
        embed (Embed): The metered embedder, inside the purpose's spend scope.
        queries (Sequence[str]): The topic queries and benchmark questions.
        limit_micro (int): Each call's largest reservation.

    Returns:
        dict[str, int]: Calls made and texts stored.

    Raises:
        RuntimeError: On a refused call; what earlier calls stored stays.
    """
    async with connection_factory() as connection:
        pending: list[Pending] = [
            *await pending_clauses(connection),
            *await pending_queries(connection, queries),
        ]
    calls = stored = 0
    for call in batches([p.text for p in pending], limit_micro):
        chosen = [pending[i] for i in call]
        result = await embed([p.text for p in chosen])
        calls += 1
        if isinstance(result, Refusal):
            raise RuntimeError(f"refused: {result.reason.value}")
        async with connection_factory() as connection:
            await store_embeddings(connection, chosen, result.vectors)
        stored += len(chosen)
    return {"calls": calls, "stored": stored, "pending": len(pending)}


def _benchmark_path() -> Path:
    # The frozen file is the repository's, not the package's: these commands run from a checkout.
    return Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "retrieval" / BENCHMARK_FILE


def _benchmark() -> Benchmark:
    return load_benchmark(_benchmark_path().read_bytes())


def queries() -> list[str]:
    """Every query text the lookups and the benchmark compare with, in a fixed order."""
    return [*TOPICS.values(), *(q.question for q in _benchmark().questions)]


async def measure(connection: Any, bench: Benchmark) -> dict[str, Any]:
    """The frozen benchmark: keyword, hybrid tuned on development, the held-out decision.

    Args:
        connection (Any): A worker connection over the loaded, indexed corpus.
        bench (Benchmark): The frozen benchmark.

    Returns:
        dict[str, Any]: The report: scores, the chosen constant, the decision, latency and
        each question's first relevant rank.
    """
    e = bench.eligibility
    on = date.fromisoformat(e["as_of"])
    depth = max(bench.depth, bench.cutoff)

    async def ranked(method: Method, k: int) -> tuple[dict[str, list[str]], list[float]]:
        found, took = {}, []
        for q in bench.questions:
            start = time.perf_counter()
            found[q.id] = await rank(
                connection, q.question, method, source=e["applies_source"],
                corpus_class=e["corpus_class"], as_of=on, limit=depth, rrf_k=k,
            )  # fmt: skip
            took.append((time.perf_counter() - start) * 1000)
        return found, took

    keyword, keyword_ms = await ranked("keyword", bench.grid[0])
    hybrid = {k: await ranked("hybrid", k) for k in bench.grid}
    dev, held = bench.split("development"), bench.split("held_out")
    tuned = {k: score(r, dev, bench.cutoff, bench.depth) for k, (r, _) in hybrid.items()}
    k = tune(tuned)
    best, best_ms = hybrid[k]
    results: dict[str, Score] = {
        "keyword": score(keyword, held, bench.cutoff, bench.depth),
        "hybrid": score(best, held, bench.cutoff, bench.depth),
    }
    return {
        "benchmark_sha256": hashlib.sha256(_benchmark_path().read_bytes()).hexdigest(),
        "embedding_model": EMBEDDING_MODEL,
        "questions": {"development": len(dev), "held_out": len(held)},
        "development": {
            "keyword": score(keyword, dev, bench.cutoff, bench.depth).as_json(),
            "hybrid": {str(kk): s.as_json() for kk, s in tuned.items()},
            "chosen_rrf_k": k,
        },
        "held_out": {m: results[m].as_json() for m in METHODS},
        "decision": decide(results["keyword"], results["hybrid"]),
        "latency_ms": {"keyword": _latency(keyword_ms), "hybrid": _latency(best_ms)},
        "ranks": [
            {
                "id": q.id,
                "split": q.split,
                "keyword": _first(keyword[q.id], q, bench.depth),
                "hybrid": _first(best[q.id], q, bench.depth),
            }
            for q in bench.questions
        ],
    }


def _first(ranked: Sequence[str], q: Any, depth: int) -> int | None:
    return next((i for i, key in enumerate(ranked[:depth], 1) if key in q.relevant), None)


def _latency(ms: Sequence[float]) -> dict[str, float]:
    ordered = sorted(ms)
    p95 = ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))]
    return {"median": round(median(ordered), 2), "p95": round(p95, 2),
            "max": round(ordered[-1], 2), "n": len(ordered)}  # fmt: skip


def corpus_files() -> list[Path]:
    """The committed corpus files, in name order."""
    folder = Path(__file__).resolve().parent / "corpora" / "rules"
    return sorted(folder.glob("*.json"))


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv (list[str]): The arguments after the program name.

    Returns:
        argparse.Namespace: The command and its options.
    """
    parser = argparse.ArgumentParser(prog="python -m spa.rules")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("load")
    idx = sub.add_parser("index")
    idx.add_argument("--max-usd", type=Decimal, required=True)
    idx.add_argument("--ai-auth", choices=("entra-cli", "entra-mi"), default="entra-cli")
    bench = sub.add_parser("benchmark")
    bench.add_argument("--report", type=Path, required=True)
    for name in ("export-embeddings", "import-embeddings"):
        sub.add_parser(name).add_argument("--file", type=Path, required=True)
    return parser.parse_args(argv)


async def _index(args: argparse.Namespace, engine: Any) -> int:
    ai = AiSettings()
    if ai.mode != "azure" or not ai.openai_endpoint or not ai.embedding_deployment:
        logger.error("rules.refused reason=ai_not_configured")
        return 1
    limit = to_micro(args.max_usd)
    config = AzureAiConfig(
        openai_endpoint=ai.openai_endpoint, safety_endpoint=ai.safety_endpoint or "",
        language_endpoint=ai.language_endpoint or "", chat_deployment=ai.chat_deployment or "",
        embedding_deployment=ai.embedding_deployment, openai_scope=ai.openai_scope,
        cognitive_scope=ai.cognitive_scope,
    )  # fmt: skip
    credential = (
        cli_identity() if args.ai_auth == "entra-cli" else managed_identity(ai.azure_client_id)
    )
    async with (
        ledger_stores(LedgerSettings()) as (store, snapshots, caller),
        azure_clients(config, credential) as ports_for,
    ):
        embedder = ports_for(LedgerGate(Ledger(store, snapshots, caller=caller))).embedder

        async def embed(texts: Sequence[str]) -> Embeddings | Refusal:
            async with spend_scope(DirectScope(PURPOSE)):
                return await embedder.embed(texts)

        done = await index(engine.begin, embed, queries(), limit)
    print(json.dumps({**done, "model": EMBEDDING_MODEL, "max_micro_usd": limit}))
    return 0


async def _main(args: argparse.Namespace) -> int:
    settings = DatabaseJobSettings()
    async with identity_engine(settings.database_url.get_secret_value(), settings.auth()) as engine:
        await require_identity(engine, "spa_worker")
        if args.command == "load":
            outcomes = {}
            for path in corpus_files():
                raw = path.read_bytes()
                async with engine.begin() as connection:
                    outcomes[path.name] = await load_document(
                        connection, parse_document(raw), hashlib.sha256(raw).hexdigest()
                    )
            print(json.dumps(outcomes, indent=2))
            return 0
        if args.command == "index":
            return await _index(args, engine)
        if args.command == "benchmark":
            async with engine.connect() as connection:
                report = await measure(connection, _benchmark())
            args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            print(json.dumps({k: report[k] for k in ("held_out", "decision", "latency_ms")}))
            return 0
        if args.command == "export-embeddings":
            async with engine.connect() as connection:
                found = await export_embeddings(connection)
            args.file.write_text(json.dumps(found, indent=1) + "\n", encoding="utf-8")
            return 0
        async with engine.begin() as connection:
            await import_embeddings(connection, json.loads(args.file.read_text("utf-8")))
        return 0


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run one rules command.

    Args:
        argv (list[str] | None): Arguments; defaults to the process arguments.

    Returns:
        int: The exit status.
    """
    args = parse_args(sys.argv[1:] if argv is None else argv)
    log_to_stderr()
    try:
        return asyncio.run(_main(args))
    except Exception as exc:
        # Only the class name: messages can carry connection details.
        logger.error("rules.failed command=%s error=%s", args.command, type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
