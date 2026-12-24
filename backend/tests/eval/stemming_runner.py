"""Live measurement of English stemming for keyword search (#3308).

What is compared and how the result is read is fixed in
``docs/eval/english-stemming.md``; this module only carries it out.

    # choose T2 on the 40 dev queries
    PYTHONPATH=src:. python -m tests.eval.stemming_runner dev
    # the held-out queries, once, with the T2 the dev result names
    PYTHONPATH=src:. python -m tests.eval.stemming_runner heldout \\
        --dev-result tests/eval/results/stemming-dev-<date>.json

It needs Postgres, Qdrant, Redis and an embedding provider like the other live
runners, and a Qdrant of its own: the keyword scores use statistics of the whole
collection, so the runner recreates it for every variant and refuses to start
when it holds points.

One run ingests the corpus once. Every variant then gets the same points with
the same dense vectors, and its own keyword vectors, written by the product's
``tasks.keyword_rebuild``. Query vectors come from the embedding cache, emptied
only between runs.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from tests.eval.metrics import ndcg_at_k, precision_at_k
from tests.eval.stats import paired_bca_ci
from tests.eval.stemming_variants import CANDIDATES, T0, T1, Variant, keyword_variant
from tests.eval.tools.corpus import Corpus, Query, load_corpus

_EVAL = Path(__file__).resolve().parent
_CORPUS = _EVAL / "fixtures" / "kagura_l.yaml"
_EXTRA = _EVAL / "fixtures" / "stemming_queries.yaml"
_RESULTS = _EVAL / "results"

ARMS = ("keyword", "semantic", "hybrid")
RUNS = 3
SEED = 3308
EXTRA_BUCKET = "english-stemming"
GUARD_BUCKETS = ("retrieval-exact", "hiragana-only")
#: Differences below this are rounding, not a change.
_EPSILON = 1e-9

# metric -> variant -> arm -> query id -> one value per run
Scores = dict[str, dict[str, dict[str, dict[str, list[float]]]]]


# --- Reading the result -------------------------------------------------------


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def query_means(scores: Mapping[str, Sequence[float]], ids: Sequence[str]) -> list[float]:
    """Each query's mean over the runs, in the order of ``ids``."""
    return [_mean(scores[query_id]) for query_id in ids]


def contrast(
    a: Mapping[str, Sequence[float]], b: Mapping[str, Sequence[float]], ids: Sequence[str]
) -> dict[str, float]:
    """``a`` − ``b`` per query with its 95% BCa interval, and how many queries moved."""
    diffs = [x - y for x, y in zip(query_means(a, ids), query_means(b, ids), strict=True)]
    interval = paired_bca_ci(diffs, seed=SEED)
    return {
        "mean": interval["mean"],
        "ci_low": interval["ci_low"],
        "ci_high": interval["ci_high"],
        "n": len(ids),
        "better": sum(d > _EPSILON for d in diffs),
        "worse": sum(d < -_EPSILON for d in diffs),
    }


def choose_candidate(hybrid: Mapping[str, float], keyword: Mapping[str, float]) -> str:
    """T2 by the dev split: hybrid, then keyword, then the order of the candidates."""
    names = [v.name for v in CANDIDATES if v.name in hybrid]
    top = max(hybrid[n] for n in names)
    names = [n for n in names if hybrid[n] >= top - 0.001]
    top = max(keyword[n] for n in names)
    return next(n for n in names if keyword[n] >= top - 0.001)


def decide(
    hybrid: Mapping[str, float],
    keyword: Mapping[str, float],
    guards: Mapping[str, Mapping[str, float]],
) -> dict[str, Any]:
    """The committed rule: the first line that holds decides.

    Args:
        hybrid: ``contrast`` of T2 − T1 on the hybrid arm.
        keyword: The same on the keyword arm.
        guards: arm -> guard bucket -> mean difference T2 − T1.
    """
    down = [
        f"{bucket} ({arm})"
        for arm, buckets in guards.items()
        for bucket, mean in buckets.items()
        if mean < -_EPSILON
    ]
    if down:
        return {"decision": "do not adopt", "because": f"guard bucket down: {', '.join(down)}"}
    if hybrid["ci_low"] > 0:
        return {"decision": "adopt", "because": "hybrid interval above 0"}
    if hybrid["mean"] >= -0.01 and keyword["mean"] >= 0.02:
        return {
            "decision": "adopt as opt-in",
            "because": "hybrid at least -0.01 and keyword at least +0.02",
        }
    return {"decision": "do not adopt", "because": "neither adoption condition holds"}


def _table(scores: Scores, queries: Sequence[Query]) -> dict[str, Any]:
    """variant -> arm -> group -> means, for the frozen queries and each bucket."""
    groups: dict[str, list[str]] = {
        "all": [q.id for q in queries if q.bucket != EXTRA_BUCKET],
    }
    for q in queries:
        name = q.bucket if q.bucket != EXTRA_BUCKET else f"{EXTRA_BUCKET}/{q.population}"
        groups.setdefault(name, []).append(q.id)
    return {
        variant: {
            arm: {
                group: {
                    "n": len(ids),
                    **{
                        metric: round(_mean(query_means(scores[metric][variant][arm], ids)), 4)
                        for metric in scores
                    },
                }
                for group, ids in groups.items()
                if ids
            }
            for arm in ARMS
        }
        for variant in scores["ndcg@10"]
    }


def summarize_heldout(
    scores: Scores, queries: Sequence[Query], t2: str, *, control_ok: bool
) -> dict[str, Any]:
    """Every number of the write-up, and the decision."""
    ndcg = scores["ndcg@10"]
    frozen = [q.id for q in queries if q.bucket != EXTRA_BUCKET]
    buckets: dict[str, list[str]] = {}
    for q in queries:
        name = q.bucket if q.bucket != EXTRA_BUCKET else f"{EXTRA_BUCKET}/{q.population}"
        buckets.setdefault(name, []).append(q.id)

    def between(a: str, b: str, arm: str, ids: Sequence[str]) -> dict[str, float]:
        return contrast(ndcg[a][arm], ndcg[b][arm], ids)

    primary = between(t2, T1.name, "hybrid", frozen)
    secondary = between(t2, T1.name, "keyword", frozen)
    by_bucket = {
        arm: {name: between(t2, T1.name, arm, ids) for name, ids in buckets.items()}
        for arm in ("hybrid", "keyword")
    }
    guards = {
        arm: {bucket: rows[bucket]["mean"] for bucket in GUARD_BUCKETS}
        for arm, rows in by_bucket.items()
    }
    verdict = (
        decide(primary, secondary, guards)
        if control_ok
        else {"decision": "invalid", "because": "the semantic arm differed between variants"}
    )
    summary: dict[str, Any] = {
        "t2": t2,
        **verdict,
        "primary_hybrid_t2_minus_t1": primary,
        "secondary_keyword_t2_minus_t1": secondary,
        "guards_t2_minus_t1": guards,
        "by_bucket_t2_minus_t1": by_bucket,
        "hybrid_minus_semantic": {
            variant: {
                metric: contrast(
                    scores[metric][variant]["hybrid"], scores[metric][variant]["semantic"], frozen
                )
                for metric in scores
            }
            for variant in ndcg
        },
    }
    if T0.name in ndcg:
        summary["t1_minus_t0"] = {
            arm: between(T1.name, T0.name, arm, frozen) for arm in ("hybrid", "keyword")
        }
    return summary


# --- Running ------------------------------------------------------------------


def load_queries(split: str) -> list[Query]:
    """The queries of a kagura_L split; with ``heldout`` the extra bucket as well."""
    queries = [q for q in load_corpus(_CORPUS).queries if q.split == split]
    if split == "heldout":
        raw = yaml.safe_load(_EXTRA.read_text(encoding="utf-8"))["queries"]
        queries += [
            Query(
                id=q["id"],
                bucket=q["bucket"],
                text=q["text"],
                relevant=tuple(q["relevant"]),
                population=q["population"],
                split=q["split"],
            )
            for q in raw
        ]
    return queries


async def _require_empty_collection(collection: str) -> None:
    from db.qdrant import get_qdrant_client

    client = get_qdrant_client()
    if await client.collection_exists(collection):
        count = (await client.count(collection)).count
        if count:
            raise RuntimeError(
                f"collection {collection!r} holds {count} points. This runner recreates it "
                "for every variant: point QDRANT_URL at an instance of its own."
            )


async def _recreate_collection(collection: str, dimensions: int) -> None:
    from db.qdrant import ensure_kagura_memories_collection, get_qdrant_client

    await get_qdrant_client().delete_collection(collection)
    await ensure_kagura_memories_collection(dimensions, collection)


async def _forget_embeddings(model: str) -> None:
    """Empty the embedding cache, so that a run gets embeddings of its own."""
    from db.redis import get_redis_client

    client = get_redis_client()
    keys = [key async for key in client.scan_iter(match=f"emb:{model}:*", count=1000)]
    if keys:
        await client.delete(*keys)


async def _index_variant(
    db: Any, context_id: Any, collection: str, dimensions: int, points: Sequence[Any]
) -> None:
    """The run's points in a new collection, with the keyword vectors of the active variant."""
    from db.qdrant import get_qdrant_client
    from services.keyword_stats import clear_keyword_stats_cache
    from tasks.keyword_rebuild import run_keyword_rebuild

    await _recreate_collection(collection, dimensions)
    for start in range(0, len(points), 100):
        await get_qdrant_client().upsert(collection, points=points[start : start + 100], wait=True)
    clear_keyword_stats_cache()
    done = await run_keyword_rebuild(db, context_id=context_id, dry_run=False)
    if done.vectors_written != len(points):
        raise RuntimeError(f"keyword vectors written for {done.vectors_written} of {len(points)}")


async def _rankings(
    svc: Any,
    queries: Sequence[Query],
    arm: str,
    id_map: Mapping[str, str],
    owner: str,
    context_id: Any,
    workspace_id: Any,
) -> dict[str, list[str]]:
    from models.schemas import RecallRequest

    ranked: dict[str, list[str]] = {}
    for query in queries:
        response = await svc.recall(
            request=RecallRequest(query=query.text, k=10, search_mode=arm),
            user_id=owner,
            current_context_id=context_id,
            current_workspace_id=workspace_id,
        )
        if response.degraded:
            raise RuntimeError(f"{query.id} ({arm}): {response.degraded_reason}")
        ranked[query.id] = [id_map[str(result.memory_id)] for result in response.results]
    return ranked


async def _one_run(
    corpus: Corpus, queries: Sequence[Query], variants: Sequence[Variant]
) -> tuple[dict[str, dict[str, dict[str, list[str]]]], str, int]:
    """variant -> arm -> query id -> ranked document ids, over one ingest."""
    from qdrant_client.models import PointStruct

    from db.base import get_db
    from db.qdrant import (
        KAGURA_MEMORIES_VECTOR_NAME,
        _admin_scroll_context_points,
        get_collection_name,
    )
    from services.memory_service import MemoryService
    from tests.eval._provisioning import provision_eval_context
    from tests.eval.runner import _ingest_corpus, _teardown

    async for db in get_db():
        owner, workspace, context, model, dimensions = await provision_eval_context(db)
        workspace_id, context_id = workspace.id, context.id
        collection = get_collection_name(model, dimensions)
        svc = MemoryService(db)
        id_map: dict[str, str] = {}
        try:
            await _forget_embeddings(model)
            await _recreate_collection(collection, dimensions)
            await _ingest_corpus(svc, corpus, owner, context_id, workspace_id, id_map)
            points = [
                PointStruct(
                    id=record.id,
                    vector={
                        KAGURA_MEMORIES_VECTOR_NAME: record.vector[KAGURA_MEMORIES_VECTOR_NAME]
                    },
                    payload=record.payload,
                )
                async for page in _admin_scroll_context_points(
                    str(context_id), with_vectors=True, collection_name=collection
                )
                for record in page
            ]
            if len(points) != len(corpus.documents):
                raise RuntimeError(f"{len(points)} points for {len(corpus.documents)} documents")
            ranked: dict[str, dict[str, dict[str, list[str]]]] = {}
            for variant in variants:
                with keyword_variant(variant):
                    await _index_variant(db, context_id, collection, dimensions, points)
                    ranked[variant.name] = {
                        arm: await _rankings(
                            svc, queries, arm, id_map, owner, context_id, workspace_id
                        )
                        for arm in ARMS
                    }
                # Progress only: no number before every run finished
                print(f"stemming-eval: {variant.name} done", file=sys.stderr, flush=True)
            return ranked, model, dimensions
        finally:
            await _teardown(svc, db, owner, context_id, workspace_id, list(id_map))
            await _recreate_collection(collection, dimensions)
    raise RuntimeError("database session unavailable - is the stack up?")


async def measure(
    queries: Sequence[Query], variants: Sequence[Variant], runs: int = RUNS
) -> dict[str, Any]:
    """Run every variant ``runs`` times and score each query."""
    from config.constants import EMBEDDING_MODEL_REGISTRY
    from config.settings import get_settings
    from db.qdrant import get_collection_name
    from tests.eval.runner import _sudachi_version

    settings = get_settings()
    model = settings.embedding_model
    # As ``provision_eval_context`` stamps the context
    dimensions = EMBEDDING_MODEL_REGISTRY.get(model, (settings.embedding_dimensions, ""))[0]
    await _require_empty_collection(get_collection_name(model, dimensions))
    previous = {
        k: os.environ.get(k) for k in ("ENABLE_NEURAL_MEMORY", "KAGURA_GRAPH_BOOST_ENABLED")
    }
    os.environ.update(dict.fromkeys(previous, "false"))
    corpus = load_corpus(_CORPUS)
    metrics = {"ndcg@10": (ndcg_at_k, 10), "p@5": (precision_at_k, 5)}
    scores: Scores = {
        metric: {v.name: {arm: {q.id: [] for q in queries} for arm in ARMS} for v in variants}
        for metric in metrics
    }
    control: list[bool] = []
    try:
        for run in range(runs):
            print(f"stemming-eval: run {run + 1} of {runs}", file=sys.stderr, flush=True)
            ranked, model, dimensions = await _one_run(corpus, queries, variants)
            first = ranked[variants[0].name]["semantic"]
            control.append(all(arms["semantic"] == first for arms in ranked.values()))
            for name, arms in ranked.items():
                for arm, by_query in arms.items():
                    for q in queries:
                        for metric, (score, k) in metrics.items():
                            value = score(by_query[q.id], set(q.relevant), k)
                            scores[metric][name][arm][q.id].append(round(value, 6))
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return {
        "scores": scores,
        "stamp": {
            "corpus": _CORPUS.name,
            "queries": len(queries),
            "runs": runs,
            "embedding_model": model,
            "embedding_dimensions": dimensions,
            "hybrid_fusion": settings.hybrid_fusion,
            "semantic_weight": 0.6,
            "recall_k": 10,
            "sudachi_dictionary": _sudachi_version(),
            "semantic_identical_per_run": control,
        },
    }


def _write(path: Path, result: dict[str, Any]) -> None:
    text = json.dumps(result, indent=1, ensure_ascii=False)
    # One line per list of numbers
    text = re.sub(r"\[\s+([-\d.,\se]+?)\s+\]", lambda m: f"[{' '.join(m[1].split())}]", text)
    path.write_text(text + "\n", encoding="utf-8")
    print(f"stemming-eval: wrote {path}")


def _main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("split", choices=("dev", "heldout"))
    parser.add_argument("--dev-result", type=Path, help="heldout: the dev result that names T2")
    args = parser.parse_args()

    from utils.datetime import utcnow

    date = utcnow().strftime("%Y-%m-%d")
    if args.split == "dev":
        queries = load_queries("public")
        measured = asyncio.run(measure(queries, [T0, T1, *CANDIDATES]))
        table = _table(measured["scores"], queries)
        chosen = choose_candidate(
            *(
                {v.name: table[v.name][arm]["all"]["ndcg@10"] for v in CANDIDATES}
                for arm in ("hybrid", "keyword")
            )
        )
        summary: dict[str, Any] = {"t2": chosen}
    else:
        if args.dev_result is None:
            parser.error("heldout needs --dev-result")
        if done := sorted(_RESULTS.glob("stemming-heldout-*.json")):
            parser.error(f"the held-out set was already used: {done[0].name}")
        chosen = json.loads(args.dev_result.read_text(encoding="utf-8"))["summary"]["t2"]
        t2 = next(v for v in CANDIDATES if v.name == chosen)
        queries = load_queries("heldout")
        measured = asyncio.run(measure(queries, [T0, T1, t2]))
        table = _table(measured["scores"], queries)
        control_ok = all(measured["stamp"]["semantic_identical_per_run"])
        summary = summarize_heldout(measured["scores"], queries, chosen, control_ok=control_ok)

    result = {
        "run_date": date,
        "split": args.split,
        "stamp": measured["stamp"],
        "summary": summary,
        "means": table,
        "per_query": measured["scores"],
    }
    _write(_RESULTS / f"stemming-{args.split}-{date}.json", result)
    print(json.dumps({"summary": summary, "stamp": measured["stamp"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
