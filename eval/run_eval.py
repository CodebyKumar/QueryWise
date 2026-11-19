"""Run the isolated retrieval evaluation.

Usage: api/.venv/bin/python eval/run_eval.py

The command requires an approved eval/testset.json created from the documents in
eval/docs/. It writes eval/results.csv, eval/REPORT.md, eval/README.md, and
eval/run_metadata.json. It never uses the production Pinecone namespace or the
production MongoDB parent_chunks collection.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import os
import random
import statistics
import subprocess
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from common import (
    CACHE_DIR,
    EVAL_DIR,
    corpus_fingerprint,
    ensure_directories,
    load_eval_documents,
    load_json,
    normalize_text,
    retry_async,
    save_json,
    sha256_text,
    stable_id,
)


TESTSET_PATH = EVAL_DIR / "testset.json"
RESULTS_PATH = EVAL_DIR / "results.csv"
REPORT_PATH = EVAL_DIR / "REPORT.md"
README_PATH = EVAL_DIR / "README.md"
METADATA_PATH = EVAL_DIR / "run_metadata.json"
EMBEDDING_CACHE_PATH = CACHE_DIR / "embedding_cache.json"
HYDE_CACHE_PATH = CACHE_DIR / "hyde_cache.json"

CONFIGS = (
    ("A", "Naive fixed chunks", False, False, "naive"),
    ("B", "Parent-child", False, False, "parent"),
    ("C", "Parent-child + HyDE", True, False, "parent"),
    ("D", "Parent-child + reranker", False, True, "parent"),
    ("E", "Parent-child + HyDE + reranker", True, True, "parent"),
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def git_revision() -> str | None:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=EVAL_DIR.parent, text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:
        return None


def percentile(values: list[float], percentile_value: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    index = (len(ordered) - 1) * percentile_value / 100
    lower, upper = math.floor(index), math.ceil(index)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)


def percent(value: float) -> str:
    return f"{100 * value:.2f}%"


def milliseconds(value: float) -> str:
    return f"{value:.2f} ms"


def fixed_chunks(content: str, size: int = 500) -> list[str]:
    """Naive baseline: non-overlapping chunks of approximately 500 characters."""
    output: list[str] = []
    start = 0
    while start < len(content):
        end = min(start + size, len(content))
        if end < len(content):
            boundary = content.rfind(" ", start + size // 2, end)
            if boundary > start:
                end = boundary
        chunk = content[start:end].strip()
        if chunk:
            output.append(chunk)
        start = max(end, start + 1)
    return output


def evidence_rank(chunks: list[dict[str, Any]], gold_evidence: str) -> int | None:
    expected = normalize_text(gold_evidence)
    for position, chunk in enumerate(chunks, start=1):
        content = normalize_text(chunk.get("metadata", {}).get("content", ""))
        if expected in content:
            return position
    return None


class EvaluationHarness:
    def __init__(self, documents: list[dict[str, str]], testset: dict[str, Any], candidate_k: int) -> None:
        # Avoid repeated invalid Gemini calls during evaluator retries.
        # The local FastEmbed fallback is used consistently and remains cacheable.
        os.environ["GOOGLE_API_KEY"] = ""
        from lib.config import settings
        settings.google_api_key = None
        self.documents = documents
        self.testset = testset
        self.candidate_k = candidate_k
        self.corpus_id = corpus_fingerprint(documents)
        base = os.getenv("EVAL_PINECONE_NAMESPACE", "eval").strip() or "eval"
        safe_base = "".join(char if char.isalnum() or char == "-" else "-" for char in base).strip("-") or "eval"
        suffix = self.corpus_id[:12]
        self.naive_namespace = f"{safe_base}-{suffix}-naive"
        self.parent_namespace = f"{safe_base}-{suffix}-parent"
        self.parent_collection = f"eval_parent_chunks_{suffix}"
        self.hyde_model = os.getenv("EVAL_HYDE_MODEL", "openai/gpt-oss-20b")
        self.embedding_cache: dict[str, list[float]] = load_json(EMBEDDING_CACHE_PATH, {})
        self.hyde_cache: dict[str, dict[str, Any]] = load_json(HYDE_CACHE_PATH, {})

        from service.rag.embedding_service import embedding_service
        from service.rag.parent_chunks_service import parent_chunks_service
        from service.rag.pinecone_service import pinecone_service
        from service.rag.rag_service import rag_service

        self.embedding_service = embedding_service
        self.parent_chunks_service = parent_chunks_service
        self.pinecone_service = pinecone_service
        self.rag_service = rag_service

    async def connect(self) -> None:
        from service.infrastructure.database_service import database_service

        if not self.pinecone_service.initialize():
            raise RuntimeError("Pinecone initialization failed; check PINECONE_API_KEY and PINECONE_INDEX_NAME.")
        await database_service.connect()
        collection = await self.parent_chunks_service.get_collection(self.parent_collection)
        await collection.create_index("id", unique=True)

    async def _batch_embeddings(self, texts: list[str]) -> list[list[float]]:
        """Indexing embeddings are cached; query embeddings are intentionally not."""
        keys = [sha256_text(text) for text in texts]
        missing_indices = [index for index, key in enumerate(keys) if key not in self.embedding_cache]
        for start in range(0, len(missing_indices), 32):
            indices = missing_indices[start : start + 32]
            batch = [texts[index] for index in indices]

            async def generate() -> list[list[float]]:
                values = await self.embedding_service.get_embeddings_batch(batch)
                if len(values) != len(batch) or any(not value for value in values):
                    raise RuntimeError("Embedding provider returned an incomplete batch.")
                return values

            values = await retry_async(generate, description="batch embedding")
            for index, vector in zip(indices, values):
                self.embedding_cache[keys[index]] = vector
            save_json(EMBEDDING_CACHE_PATH, self.embedding_cache)
        return [self.embedding_cache[key] for key in keys]

    async def _query_embedding(self, query: str) -> list[float]:
        async def generate() -> list[float]:
            vector = await self.embedding_service.get_embedding(query)
            if not vector:
                raise RuntimeError("Embedding provider returned an empty query vector.")
            return vector

        return await retry_async(generate, description="query embedding")

    async def index_documents(self) -> dict[str, int]:
        """Upsert only into corpus-fingerprinted eval namespaces and collection."""
        naive_vectors: list[dict[str, Any]] = []
        parent_vectors: list[dict[str, Any]] = []
        parent_records: list[dict[str, Any]] = []

        for document in self.documents:
            source_doc = document["source_doc"]
            title = document["title"]
            content = document["content"]

            naive_texts = fixed_chunks(content)
            naive_embeddings = await self._batch_embeddings(naive_texts)
            for ordinal, (text, vector) in enumerate(zip(naive_texts, naive_embeddings)):
                naive_vectors.append(
                    {
                        "id": stable_id("eval_naive", self.corpus_id, source_doc, str(ordinal), text),
                        "values": vector,
                        "metadata": {"content": text, "title": title, "source_filename": source_doc, "eval_corpus": self.corpus_id},
                    }
                )

            parents, children = self.rag_service._chunk_document_small_to_big(content, title)
            parent_id_map: dict[str, str] = {}
            for ordinal, parent in enumerate(parents):
                parent_text = parent["metadata"]["content"]
                parent_id = stable_id("eval_parent", self.corpus_id, source_doc, str(ordinal), parent_text)
                parent_id_map[parent["id"]] = parent_id
                parent_records.append(
                    {
                        "id": parent_id,
                        "metadata": {
                            **parent["metadata"],
                            "source_filename": source_doc,
                            "eval_corpus": self.corpus_id,
                        },
                    }
                )

            child_texts = [child["content"] for child in children]
            child_embeddings = await self._batch_embeddings(child_texts)
            for ordinal, (child, vector) in enumerate(zip(children, child_embeddings)):
                parent_vectors.append(
                    {
                        "id": stable_id("eval_child", self.corpus_id, source_doc, str(ordinal), child["content"]),
                        "values": vector,
                        "metadata": {
                            "content": child["content"],
                            "parent_id": parent_id_map[child["parent_id"]],
                            "title": title,
                            "source_filename": source_doc,
                            "chunk_index": ordinal,
                            "is_fallback": False,
                            "eval_corpus": self.corpus_id,
                        },
                    }
                )

        await self.pinecone_service.upsert_vectors(naive_vectors, namespace=self.naive_namespace)
        await self.pinecone_service.upsert_vectors(parent_vectors, namespace=self.parent_namespace)
        stored = await self.parent_chunks_service.store_parent_chunks(parent_records, collection_name=self.parent_collection)
        if not stored:
            raise RuntimeError("Failed to store evaluation parent chunks in MongoDB.")
        return {"naive_vectors": len(naive_vectors), "parent_vectors": len(parent_vectors), "parent_chunks": len(parent_records)}

    async def hyde(self, question: str) -> tuple[str, float, bool]:
        key = stable_id("hyde", self.hyde_model, question)
        cached = self.hyde_cache.get(key)
        if cached:
            return cached["enhanced_query"], float(cached["generation_ms"]), True
        api_keys = {"model": self.hyde_model}

        async def generate() -> str:
            value = await self.rag_service.pre_retrieval_module(
                question, api_keys=api_keys, temperature=0
            )
            if value == question:
                raise RuntimeError("HyDE returned the original question instead of a hypothetical passage.")
            return value

        started = time.perf_counter()
        enhanced = await retry_async(generate, description="HyDE generation")
        elapsed_ms = (time.perf_counter() - started) * 1000
        self.hyde_cache[key] = {"enhanced_query": enhanced, "generation_ms": elapsed_ms, "model": self.hyde_model}
        save_json(HYDE_CACHE_PATH, self.hyde_cache)
        return enhanced, elapsed_ms, False

    async def retrieve_naive(self, query: str) -> tuple[list[dict[str, Any]], float]:
        started = time.perf_counter()
        vector = await self._query_embedding(query)
        chunks = await self.pinecone_service.query_vectors(vector, self.candidate_k, namespace=self.naive_namespace)
        return chunks, (time.perf_counter() - started) * 1000

    async def retrieve_parent(self, query: str) -> tuple[list[dict[str, Any]], float]:
        started = time.perf_counter()

        async def retrieve() -> list[dict[str, Any]]:
            chunks = await self.rag_service.retrieval_module(
                query,
                top_k=self.candidate_k,
                similarity_threshold=0.3,
                namespace=self.parent_namespace,
                parent_collection=self.parent_collection,
            )
            if not chunks:
                raise RuntimeError("Parent-child retrieval returned no chunks for the evaluation corpus.")
            return chunks

        chunks = await retry_async(retrieve, description="parent-child retrieval")
        return chunks, (time.perf_counter() - started) * 1000

    async def rerank(self, question: str, chunks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], float]:
        started = time.perf_counter()
        reranked = await self.rag_service.post_retrieval_module(
            chunks, question, target_count=5, min_relevance_score=0.35
        )
        return reranked, (time.perf_counter() - started) * 1000

    async def run(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        semaphore = asyncio.Semaphore(4)

        async def run_example(example: dict[str, Any]) -> list[dict[str, Any]]:
            example_rows: list[dict[str, Any]] = []
            async with semaphore:
                for code, label, use_hyde, use_reranker, index_kind in CONFIGS:
                    question = example["question"]
                    hyde_ms = 0.0
                    hyde_cache_hit = False
                    query = question
                    if use_hyde:
                        query, hyde_ms, hyde_cache_hit = await self.hyde(question)

                    if index_kind == "naive":
                        retrieved, retrieval_ms = await self.retrieve_naive(query)
                    else:
                        retrieved, retrieval_ms = await self.retrieve_parent(query)

                    rerank_ms = 0.0
                    final_chunks = retrieved
                    if use_reranker:
                        final_chunks, rerank_ms = await self.rerank(question, retrieved)

                    rank = evidence_rank(final_chunks, example["gold_evidence"])
                    example_rows.append(
                        {
                            "config": code,
                            "config_name": label,
                            "question_id": example.get("id", stable_id("question", question)),
                            "question_type": example["question_type"],
                            "question": question,
                            "gold_answer": example["gold_answer"],
                            "gold_evidence": example["gold_evidence"],
                            "source_doc": example["source_doc"],
                            "evidence_rank": rank or "",
                            "hit_at_1": int(rank == 1),
                            "hit_at_3": int(rank is not None and rank <= 3),
                            "hit_at_5": int(rank is not None and rank <= 5),
                            "reciprocal_rank_at_5": 0.0 if rank is None or rank > 5 else 1.0 / rank,
                            "ndcg_at_5": 0.0 if rank is None or rank > 5 else 1.0 / math.log2(rank + 1),
                            "candidate_count": len(retrieved),
                            "returned_count": len(final_chunks),
                            "retrieval_ms": retrieval_ms,
                            "hyde_ms_cold": hyde_ms,
                            "hyde_cache_hit": int(hyde_cache_hit),
                            "rerank_ms": rerank_ms,
                            "retrieved_ids": "|".join(str(chunk.get("id", "")) for chunk in final_chunks[:5]),
                        }
                    )
                    print(f"{code} {example.get('id', '?')}: rank={rank or '-'}")
            return example_rows

        batched_rows = await asyncio.gather(
            *(run_example(example) for example in self.testset["examples"])
        )
        for example_rows in batched_rows:
            rows.extend(example_rows)
        return rows


def validate_testset(testset: dict[str, Any], documents: list[dict[str, str]], corpus_id: str) -> None:
    if testset.get("metadata", {}).get("review_status") != "approved":
        raise ValueError(
            "eval/testset.json is not approved. Review every item and set metadata.review_status to 'approved' before evaluating."
        )
    examples = testset.get("examples")
    if not isinstance(examples, list) or len(examples) != 40:
        raise ValueError("The approved test set must contain exactly 40 examples.")
    if testset.get("metadata", {}).get("corpus_fingerprint") != corpus_id:
        raise ValueError("The test set was created for a different document corpus. Regenerate and review it.")
    source_text = {document["source_doc"]: normalize_text(document["content"]) for document in documents}
    required_types = {"direct": 15, "paraphrased": 15, "contextual": 10}
    counts = defaultdict(int)
    seen_ids: set[str] = set()
    for example in examples:
        for field in ("id", "question", "gold_answer", "gold_evidence", "source_doc", "question_type"):
            if not isinstance(example.get(field), str) or not example[field].strip():
                raise ValueError(f"A test-set example is missing a non-empty {field!r} field.")
        if example["id"] in seen_ids:
            raise ValueError(f"Duplicate test-set id: {example['id']}")
        seen_ids.add(example["id"])
        counts[example["question_type"]] += 1
        if example["source_doc"] not in source_text:
            raise ValueError(f"Unknown source document: {example['source_doc']}")
        if normalize_text(example["gold_evidence"]) not in source_text[example["source_doc"]]:
            raise ValueError(f"Gold evidence for {example['id']} is not a verbatim span in its source document.")
    if dict(counts) != required_types:
        raise ValueError(f"Question-type mix must be {required_types}; found {dict(counts)}.")


def metric_summary(rows: list[dict[str, Any]]) -> dict[str, float | int]:
    n = len(rows)
    if not n:
        return {"n": 0}
    average = lambda key: sum(float(row[key]) for row in rows) / n
    return {
        "n": n,
        "hit_at_1": average("hit_at_1"),
        "hit_at_3": average("hit_at_3"),
        "hit_at_5": average("hit_at_5"),
        "mrr_at_5": average("reciprocal_rank_at_5"),
        "ndcg_at_5": average("ndcg_at_5"),
        "retrieval_mean_ms": average("retrieval_ms"),
        "retrieval_p50_ms": percentile([float(row["retrieval_ms"]) for row in rows], 50),
        "retrieval_p95_ms": percentile([float(row["retrieval_ms"]) for row in rows], 95),
        "hyde_mean_ms_cold": average("hyde_ms_cold"),
        "rerank_mean_ms": average("rerank_ms"),
    }


def bootstrap_delta(a_rows: list[dict[str, Any]], e_rows: list[dict[str, Any]], key: str) -> tuple[float, float]:
    paired = {row["question_id"]: float(row[key]) for row in a_rows}
    deltas = [float(row[key]) - paired[row["question_id"]] for row in e_rows]
    randomizer = random.Random(20261119)
    samples = []
    for _ in range(2_000):
        samples.append(sum(randomizer.choice(deltas) for _ in deltas) / len(deltas))
    return percentile(samples, 2.5), percentile(samples, 97.5)


def write_results(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    with RESULTS_PATH.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def render_report(rows: list[dict[str, Any]], metadata: dict[str, Any]) -> str:
    by_config = {code: [row for row in rows if row["config"] == code] for code, *_ in CONFIGS}
    summaries = {code: metric_summary(config_rows) for code, config_rows in by_config.items()}
    n = len(next(iter(by_config.values())))
    lines = [
        "# Isolated RAG Retrieval Evaluation",
        "",
        f"Run timestamp (UTC): {metadata['run_timestamp_utc']}",
        f"Test set: **N={n}** approved, document-grounded questions across {metadata['document_count']} documents.",
        f"Corpus fingerprint: `{metadata['corpus_fingerprint']}`.",
        "",
        "## Method",
        "",
        "All configurations use the same embedding service and a corpus-fingerprinted isolated Pinecone namespace. Parent chunks are stored only in the matching isolated MongoDB collection. A hit means a returned text span contains the case- and whitespace-normalized verbatim gold evidence. This is a retrieval benchmark, not a claim of end-to-end answer accuracy.",
        "",
        "| Config | N | Hit@1 | Hit@3 | Hit@5 | MRR@5 | nDCG@5 | Retrieval mean / p50 / p95 | HyDE cold mean | Rerank mean |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for code, label, *_ in CONFIGS:
        summary = summaries[code]
        lines.append(
            f"| {code}: {label} | {summary['n']} | {percent(summary['hit_at_1'])} | {percent(summary['hit_at_3'])} | {percent(summary['hit_at_5'])} | {percent(summary['mrr_at_5'])} | {percent(summary['ndcg_at_5'])} | {milliseconds(summary['retrieval_mean_ms'])} / {milliseconds(summary['retrieval_p50_ms'])} / {milliseconds(summary['retrieval_p95_ms'])} | {milliseconds(summary['hyde_mean_ms_cold'])} | {milliseconds(summary['rerank_mean_ms'])} |"
        )

    a, e = summaries["A"], summaries["E"]
    h5_low, h5_high = bootstrap_delta(by_config["A"], by_config["E"], "hit_at_5")
    mrr_low, mrr_high = bootstrap_delta(by_config["A"], by_config["E"], "reciprocal_rank_at_5")
    lines += [
        "",
        "## Full pipeline versus naive baseline",
        "",
        f"For N={n}, E−A is {percent(e['hit_at_5'] - a['hit_at_5'])} for Hit@5 (paired bootstrap 95% CI: {percent(h5_low)} to {percent(h5_high)}) and {percent(e['mrr_at_5'] - a['mrr_at_5'])} for MRR@5 (95% CI: {percent(mrr_low)} to {percent(mrr_high)}).",
        "",
        "## Breakdown by question type",
        "",
        "| Type | Config | N | Hit@1 | Hit@3 | Hit@5 | MRR@5 |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for question_type in ("direct", "paraphrased", "contextual"):
        for code, label, *_ in CONFIGS:
            summary = metric_summary([row for row in by_config[code] if row["question_type"] == question_type])
            lines.append(
                f"| {question_type} | {code}: {label} | {summary['n']} | {percent(summary['hit_at_1'])} | {percent(summary['hit_at_3'])} | {percent(summary['hit_at_5'])} | {percent(summary['mrr_at_5'])} |"
            )

    naive = {row["question_id"]: row for row in by_config["A"]}
    full = {row["question_id"]: row for row in by_config["E"]}
    wins = [row for question_id, row in full.items() if row["hit_at_5"] and not naive[question_id]["hit_at_5"]][:3]
    lines += ["", "## Full-pipeline wins over naive", ""]
    if wins:
        for row in wins:
            lines.append(f"- `{row['question_id']}`: {row['question']} (full evidence rank: {row['evidence_rank']}; naive: miss at 5)")
    else:
        lines.append("- None in this test run.")

    failures = [row for row in by_config["E"] if not row["hit_at_5"]]
    lines += ["", "## Full-pipeline failures", ""]
    if failures:
        for row in failures:
            lines.append(f"- `{row['question_id']}` ({row['question_type']}): {row['question']} — source `{row['source_doc']}`.")
    else:
        lines.append(f"- None: the full pipeline found the gold evidence in the top 5 for all N={n} questions.")

    lines += [
        "",
        "## Reproducibility notes",
        "",
        f"- Pinecone namespaces: `{metadata['naive_namespace']}` and `{metadata['parent_namespace']}`.",
        f"- MongoDB collection: `{metadata['parent_collection']}`.",
        f"- Candidate pool: top {metadata['candidate_k']} vectors before parent deduplication/reranking.",
        f"- HyDE model: `{metadata['hyde_model']}`, temperature 0; outputs are cached in `eval/cache/hyde_cache.json`. Cached runs reuse the first-run HyDE duration as the cold-stage latency.",
        "- FlashRank reranking uses the production `ms-marco-MiniLM-L-12-v2` service. Retrieval latency includes query embedding and retrieval; HyDE and reranking are reported separately.",
        "- N=40 is a small, corpus-specific benchmark. Do not present it as a general benchmark or as end-to-end answer correctness.",
        "",
    ]
    return "\n".join(lines)


def write_readme(report: str) -> None:
    content = """# RAG Evaluation Harness

This directory contains an isolated, reproducible benchmark for the API RAG retrieval pipeline. It creates corpus-fingerprinted Pinecone namespaces and a separate MongoDB collection; it does not index into the production namespace or `parent_chunks` collection.

## Workflow

1. Put 3–5 representative `.pdf`, `.docx`, `.html`, `.md`, or `.txt` files in `eval/docs/`.
2. Run `api/.venv/bin/python eval/create_testset.py`.
3. Review every item in `eval/testset.json` and change `metadata.review_status` to `approved`.
4. Run `api/.venv/bin/python eval/run_eval.py`.

The evaluator writes per-question data to `results.csv` and a detailed report to `REPORT.md`. HyDE and indexing embedding caches are intentionally local to `eval/cache/`.

## Latest completed evaluation

"""
    README_PATH.write_text(content + report, encoding="utf-8")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-k", type=int, default=50, choices=range(1, 51), metavar="1..50")
    args = parser.parse_args()

    ensure_directories()
    documents = await load_eval_documents()
    corpus_id = corpus_fingerprint(documents)
    testset = load_json(TESTSET_PATH, None)
    if not testset:
        raise FileNotFoundError("Missing eval/testset.json. Run eval/create_testset.py, then review it before evaluation.")
    validate_testset(testset, documents, corpus_id)

    harness = EvaluationHarness(documents, testset, args.candidate_k)
    await harness.connect()
    index_counts = await harness.index_documents()
    rows = await harness.run()
    write_results(rows)
    metadata = {
        "run_timestamp_utc": utc_now(),
        "git_revision": git_revision(),
        "corpus_fingerprint": corpus_id,
        "document_count": len(documents),
        "question_count": len(testset["examples"]),
        "candidate_k": args.candidate_k,
        "hyde_model": harness.hyde_model,
        "naive_namespace": harness.naive_namespace,
        "parent_namespace": harness.parent_namespace,
        "parent_collection": harness.parent_collection,
        "index_counts": index_counts,
    }
    save_json(METADATA_PATH, metadata)
    report = render_report(rows, metadata)
    REPORT_PATH.write_text(report, encoding="utf-8")
    write_readme(report)
    print(f"Wrote {RESULTS_PATH}, {REPORT_PATH}, and {README_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
