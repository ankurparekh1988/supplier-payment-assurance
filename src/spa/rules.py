"""Procedure rules: load the corpus, index it, and measure retrieval, as the worker.

Run one of::

    python -m spa.rules load
    python -m spa.rules index --max-usd 0.01 [--dry-run] [--pause-s 60]
    python -m spa.rules benchmark --report PATH
    python -m spa.rules export-embeddings --file PATH
    python -m spa.rules import-embeddings --file PATH

``load`` inserts every corpus file under ``spa/corpora/rules`` that isn't loaded yet; a
version already loaded from another file is refused. ``index`` embeds every clause, topic
query and benchmark question that has no stored embedding, in calls of at most 32 texts,
each under the ``retrieval_index`` spending purpose of the month's budget (whose limit the
ledger checks per attempt). It prints every call's reservation first and sends nothing if
their sum exceeds ``--max-usd``; ``--dry-run`` stops after printing. It waits ``--pause-s``
seconds (default 60) between calls, to stay under the embeddings deployment's tokens per
minute. It stops at the first
refusal, keeps what earlier calls stored and stores nothing from the refused call.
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
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from statistics import median
from typing import Any, Final

from spa.adapters.metered import AzureAiConfig, azure_clients
from spa.app.ai import AiOperation, Attempt, Embeddings, Refusal
from spa.app.prices import PRICE_VERSION, max_cost
from spa.app.spend import DirectScope, Ledger, LedgerGate, spend_scope
from spa.app.spend_owner import micro_usd
from spa.db.engine import identity_engine, require_identity
from spa.db.rules import (
    EMBEDDING_MODEL,
    Pending,
    benchmark_inputs,
    export_embeddings,
    import_embeddings,
    load_document,
    pending_clauses,
    pending_queries,
    rank,
    store_embeddings,
)
from spa.domain.ledger import BudgetError
from spa.domain.rules import (
    METHODS,
    TOPICS,
    Benchmark,
    Method,
    Score,
    benchmark_problem,
    decide,
    load_benchmark,
    parse_document,
    score,
    tune,
)
from spa.main import ai_identity, ledger_stores, log_to_stderr
from spa.settings import AiSettings, DatabaseJobSettings, LedgerSettings

logger = logging.getLogger("spa.rules")

PURPOSE: Final = "retrieval_index"
"""The month budget's direct purpose every indexing call spends under."""
BENCHMARK_FILE: Final = "camden-benchmark.json"
INPUTS_PER_CALL: Final = 32
"""Texts per call, so the response stays under the reader's 1 MiB limit: 32 vectors of
1,024 numbers, even at 24 characters a number, come to about 0.8 MB."""

Embed = Callable[[Sequence[str]], Awaitable[Embeddings | Refusal]]


class PlanError(ValueError):
    """The plan's reservations exceed the aggregate limit; nothing is sent."""


@dataclass(frozen=True)
class Plan:
    """Every call of an indexing run, fixed before the first is sent.

    Attributes:
        calls (tuple[tuple[int, ...], ...]): Each call's input indexes, in order.
        reserved (tuple[int, ...]): Each call's rounded reservation, in micro-USD: what the
            ledger will reserve for it.
    """

    calls: tuple[tuple[int, ...], ...]
    reserved: tuple[int, ...]

    @property
    def total(self) -> int:
        """The summed reservations, in micro-USD."""
        return sum(self.reserved)

    def as_json(self) -> dict[str, Any]:
        """The plan as counts and amounts."""
        return {
            "calls": len(self.calls), "inputs": [len(c) for c in self.calls],
            "reserved_micro_usd": list(self.reserved), "total_micro_usd": self.total,
        }  # fmt: skip


def plan(texts: Sequence[str], limit_micro: int) -> Plan:
    """Split texts, in order, into calls of at most ``INPUTS_PER_CALL`` inputs.

    The ledger reserves an embeddings call by its input bytes, which bound its tokens, so
    the summed reservations bound the run's cost. Each call's own ceiling is the month's
    ``retrieval_index`` purpose, which the ledger checks per attempt.

    Args:
        texts (Sequence[str]): The inputs, in order.
        limit_micro (int): The whole run's largest summed reservation, in micro-USD.

    Returns:
        Plan: The calls and their reservations.

    Raises:
        PlanError: If the summed reservations exceed ``limit_micro``.
    """
    calls = tuple(
        tuple(range(start, min(start + INPUTS_PER_CALL, len(texts))))
        for start in range(0, len(texts), INPUTS_PER_CALL)
    )
    found = Plan(calls, tuple(_reserved([texts[i] for i in call]) for call in calls))
    if found.total > limit_micro:
        raise PlanError(f"reservations total {found.total} micro-USD, over {limit_micro}")
    return found


def _reserved(inputs: Sequence[str]) -> int:
    body = json.dumps({"input": list(inputs)}).encode()
    return max_cost(Attempt(AiOperation.EMBEDDINGS, body), PRICE_VERSION)


async def pending_texts(
    connection_factory: Callable[[], Any], queries: Sequence[str]
) -> list[Pending]:
    """What has no embedding yet: clauses in rulebook, version and clause order, then queries.

    Args:
        connection_factory (Callable[[], Any]): Opens a worker transaction.
        queries (Sequence[str]): The topic queries and benchmark questions.

    Returns:
        list[Pending]: The texts to embed, in the order a plan splits them.
    """
    async with connection_factory() as connection:
        return [*await pending_clauses(connection), *await pending_queries(connection, queries)]


async def index(
    connection_factory: Callable[[], Any],
    embed: Embed,
    pending: Sequence[Pending],
    planned: Plan,
    *,
    pause_s: float = 0,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    """Send the planned calls in order, storing each call's vectors before the next.

    Args:
        connection_factory (Callable[[], Any]): Opens a worker transaction.
        embed (Embed): The metered embedder, inside the purpose's spend scope.
        pending (Sequence[Pending]): The texts the plan was made from.
        planned (Plan): The calls, checked against the limit before this runs.
        pause_s (float): Seconds to wait before each call after the first.
        sleep (Callable[[float], Awaitable[None]]): Tests only; waits that long.

    Returns:
        dict[str, Any]: Calls sent and texts stored, and the refusal that stopped the run, if
        any: what earlier calls stored stays, and nothing later is sent.
    """
    calls = stored = 0
    for n, call in enumerate(planned.calls):
        if n and pause_s:
            await sleep(pause_s)
        chosen = [pending[i] for i in call]
        result = await embed([p.text for p in chosen])
        calls += 1
        if isinstance(result, Refusal):
            return {"calls": calls, "stored": stored, "refused": result.reason.value}
        async with connection_factory() as connection:
            await store_embeddings(connection, chosen, result.vectors)
        stored += len(chosen)
    return {"calls": calls, "stored": stored, "refused": None}


def _max_usd(value: str) -> int:
    # Dollars in, whole micro-dollars out, as the ledger's own command line reads them.
    try:
        return micro_usd(value, "--max-usd")
    except BudgetError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _seconds(value: str) -> float:
    seconds = float(value)
    if not 0 <= seconds <= 3600:
        raise argparse.ArgumentTypeError("--pause-s must be from 0 to 3600")
    return seconds


def _benchmark_path() -> Path:
    # The frozen file is the repository's, not the package's: these commands run from a checkout.
    return Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "retrieval" / BENCHMARK_FILE


def _benchmark() -> Benchmark:
    return load_benchmark(_benchmark_path().read_bytes())


def queries() -> list[str]:
    """Every query text the lookups and the benchmark compare with, in a fixed order."""
    return [*TOPICS.values(), *(q.question for q in _benchmark().questions)]


class BenchmarkRefusedError(RuntimeError):
    """The inputs would make the comparison invalid; nothing was scored."""


async def measure(connection: Any, bench: Benchmark) -> dict[str, Any]:
    """The frozen benchmark: keyword, hybrid tuned on development, the held-out decision.

    Args:
        connection (Any): A worker connection over the loaded, indexed corpus.
        bench (Benchmark): The frozen benchmark.

    Returns:
        dict[str, Any]: The report: coverage, scores, the chosen constant, the decision,
        latency and each question's first relevant rank.

    Raises:
        BenchmarkRefusedError: Unless the frozen corpus versions alone are in force and every
            clause and question has the model's embedding.
    """
    e = bench.eligibility
    on = date.fromisoformat(e["as_of"])
    depth = max(bench.depth, bench.cutoff)
    inputs = await benchmark_inputs(
        connection, source=e["applies_source"], corpus_class=e["corpus_class"], as_of=on,
        questions=[q.question for q in bench.questions], topics=list(TOPICS.values()),
    )  # fmt: skip
    problem = benchmark_problem(inputs, bench)
    if problem is not None:
        raise BenchmarkRefusedError(problem)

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
        "coverage": {
            "clauses": [inputs.clauses_embedded, inputs.clauses],
            "questions": [inputs.questions_embedded, inputs.questions],
            "topics": [inputs.topics_embedded, inputs.topics],
        },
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
    idx.add_argument("--max-usd", type=_max_usd, required=True)
    idx.add_argument("--dry-run", action="store_true")
    idx.add_argument("--pause-s", type=_seconds, default=60)
    bench = sub.add_parser("benchmark")
    bench.add_argument("--report", type=Path, required=True)
    for name in ("export-embeddings", "import-embeddings"):
        sub.add_parser(name).add_argument("--file", type=Path, required=True)
    return parser.parse_args(argv)


async def _index(args: argparse.Namespace, engine: Any) -> int:
    pending = await pending_texts(engine.begin, queries())
    try:
        planned = plan([p.text for p in pending], args.max_usd)
    except PlanError as exc:
        logger.error("rules.refused reason=plan_over_limit detail=%s", exc)
        return 1
    # The whole plan is shown before anything is sent, and a dry run stops here.
    print(json.dumps({"plan": planned.as_json(), "pending": len(pending)}), flush=True)
    if args.dry_run or not planned.calls:
        return 0
    ai = AiSettings()
    if ai.mode != "azure" or not ai.openai_endpoint or not ai.embedding_deployment:
        logger.error("rules.refused reason=ai_not_configured")
        return 1
    config = AzureAiConfig(
        openai_endpoint=ai.openai_endpoint, safety_endpoint=ai.safety_endpoint or "",
        language_endpoint=ai.language_endpoint or "", chat_deployment=ai.chat_deployment or "",
        embedding_deployment=ai.embedding_deployment, openai_scope=ai.openai_scope,
        cognitive_scope=ai.cognitive_scope,
    )  # fmt: skip
    credential = ai_identity(ai)
    async with (
        ledger_stores(LedgerSettings()) as (store, snapshots, caller),
        azure_clients(config, credential) as ports_for,
    ):
        embedder = ports_for(LedgerGate(Ledger(store, snapshots, caller=caller))).embedder

        async def embed(texts: Sequence[str]) -> Embeddings | Refusal:
            async with spend_scope(DirectScope(PURPOSE)):
                return await embedder.embed(texts)

        done = await index(engine.begin, embed, pending, planned, pause_s=args.pause_s)
    print(json.dumps({**done, "model": EMBEDDING_MODEL}))
    if done["refused"] is not None:
        logger.error("rules.refused reason=%s stored=%d", done["refused"], done["stored"])
        return 1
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
            try:
                async with engine.connect() as connection:
                    report = await measure(connection, _benchmark())
            except BenchmarkRefusedError as exc:
                logger.error("rules.refused reason=%s", exc)
                return 1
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
