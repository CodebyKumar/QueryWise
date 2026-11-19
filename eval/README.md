# RAG Evaluation Harness

This directory contains an isolated, reproducible benchmark for the API RAG retrieval pipeline. It creates corpus-fingerprinted Pinecone namespaces and a separate MongoDB collection; it does not index into the production namespace or `parent_chunks` collection.

## Workflow

1. Put 3–5 representative `.pdf`, `.docx`, `.html`, `.md`, or `.txt` files in `eval/docs/`.
2. Run `api/.venv/bin/python eval/create_testset.py`.
3. Review every item in `eval/testset.json` and change `metadata.review_status` to `approved`.
4. Run `api/.venv/bin/python eval/run_eval.py`.

The evaluator writes per-question data to `results.csv` and a detailed report to `REPORT.md`. HyDE and indexing embedding caches are intentionally local to `eval/cache/`.

## Latest completed evaluation

# Isolated RAG Retrieval Evaluation

Run timestamp (UTC): 2026-11-19T06:38:59.420043+00:00
Test set: **N=40** approved, document-grounded questions across 5 documents.
Corpus fingerprint: `e4eac3957488c6c6b8ed7bc69b54640a4d12313cf3342c435e5e10db91594c12`.

## Method

All configurations use the same embedding service and a corpus-fingerprinted isolated Pinecone namespace. Parent chunks are stored only in the matching isolated MongoDB collection. A hit means a returned text span contains the case- and whitespace-normalized verbatim gold evidence. This is a retrieval benchmark, not a claim of end-to-end answer accuracy.

| Config | N | Hit@1 | Hit@3 | Hit@5 | MRR@5 | nDCG@5 | Retrieval mean / p50 / p95 | HyDE cold mean | Rerank mean |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A: Naive fixed chunks | 40 | 17.50% | 20.00% | 27.50% | 20.25% | 21.98% | 1453.42 ms / 845.98 ms / 3881.31 ms | 0.00 ms | 0.00 ms |
| B: Parent-child | 40 | 15.00% | 15.00% | 37.50% | 20.12% | 24.25% | 3525.71 ms / 2813.28 ms / 8166.36 ms | 0.00 ms | 0.00 ms |
| C: Parent-child + HyDE | 40 | 32.50% | 32.50% | 45.00% | 35.25% | 37.55% | 2687.07 ms / 1350.19 ms / 8169.34 ms | 3415.40 ms | 0.00 ms |
| D: Parent-child + reranker | 40 | 47.50% | 77.50% | 82.50% | 63.75% | 68.58% | 3700.44 ms / 3248.32 ms / 8437.83 ms | 0.00 ms | 2130.49 ms |
| E: Parent-child + HyDE + reranker | 40 | 57.50% | 62.50% | 67.50% | 60.42% | 62.15% | 5935.77 ms / 5708.43 ms / 10602.71 ms | 4014.00 ms | 3125.19 ms |

## Full pipeline versus naive baseline

For N=40, E−A is 40.00% for Hit@5 (paired bootstrap 95% CI: 25.00% to 55.00%) and 40.17% for MRR@5 (95% CI: 25.54% to 54.42%).

## Breakdown by question type

| Type | Config | N | Hit@1 | Hit@3 | Hit@5 | MRR@5 |
|---|---|---:|---:|---:|---:|---:|
| direct | A: Naive fixed chunks | 15 | 6.67% | 6.67% | 26.67% | 10.67% |
| direct | B: Parent-child | 15 | 6.67% | 6.67% | 6.67% | 6.67% |
| direct | C: Parent-child + HyDE | 15 | 26.67% | 26.67% | 53.33% | 32.33% |
| direct | D: Parent-child + reranker | 15 | 33.33% | 80.00% | 80.00% | 56.67% |
| direct | E: Parent-child + HyDE + reranker | 15 | 80.00% | 80.00% | 80.00% | 80.00% |
| paraphrased | A: Naive fixed chunks | 15 | 40.00% | 46.67% | 46.67% | 43.33% |
| paraphrased | B: Parent-child | 15 | 33.33% | 33.33% | 66.67% | 41.67% |
| paraphrased | C: Parent-child + HyDE | 15 | 53.33% | 53.33% | 60.00% | 55.00% |
| paraphrased | D: Parent-child + reranker | 15 | 66.67% | 73.33% | 86.67% | 73.33% |
| paraphrased | E: Parent-child + HyDE + reranker | 15 | 66.67% | 80.00% | 93.33% | 74.44% |
| contextual | A: Naive fixed chunks | 10 | 0.00% | 0.00% | 0.00% | 0.00% |
| contextual | B: Parent-child | 10 | 0.00% | 0.00% | 40.00% | 8.00% |
| contextual | C: Parent-child + HyDE | 10 | 10.00% | 10.00% | 10.00% | 10.00% |
| contextual | D: Parent-child + reranker | 10 | 40.00% | 80.00% | 80.00% | 60.00% |
| contextual | E: Parent-child + HyDE + reranker | 10 | 10.00% | 10.00% | 10.00% | 10.00% |

## Full-pipeline wins over naive

- `direct-07`: What has driven the evolution of RAG? (full evidence rank: 1; naive: miss at 5)
- `direct-08`: What has driven the evolution of RAG? (full evidence rank: 1; naive: miss at 5)
- `direct-09`: What has driven the evolution of RAG? (full evidence rank: 1; naive: miss at 5)

## Full-pipeline failures

- `direct-02` (direct): What has markedly enhanced the capabilities of Large Language Models (LLMs)? — source `resrachpaper.pdf`.
- `direct-06` (direct): What is the description of the issue? — source `modularRAG.html`.
- `direct-11` (direct): What is the arXiv identifier of the paper? — source `modularRAG.html`.
- `paraphrased-11` (paraphrased): Who is the main contact for this paper? — source `modularRAG.html`.
- `contextual-01` (contextual): What has driven the evolution of RAG, and what challenge has arisen due to rapid advancements? — source `modularRAG.html`.
- `contextual-02` (contextual): Which RAG patterns are identified in the paper, and what opportunities does modular RAG present for their deployment? — source `resrachpaper.pdf`.
- `contextual-03` (contextual): Which RAG patterns are identified in the paper, and what opportunities does modular RAG present for their deployment? — source `text.docx`.
- `contextual-04` (contextual): Which RAG patterns are identified in the paper, and what opportunities does modular RAG present for their deployment? — source `text.md`.
- `contextual-05` (contextual): Which RAG patterns are identified in the paper, and what opportunities does modular RAG present for their deployment? — source `text.txt`.
- `contextual-07` (contextual): What opportunities does Modular RAG present, and what foundation does the paper establish for the continued evolution and practical deployment of RAG technologies? — source `resrachpaper.pdf`.
- `contextual-08` (contextual): What opportunities does Modular RAG present, and what foundation does the paper establish for the continued evolution and practical deployment of RAG technologies? — source `text.docx`.
- `contextual-09` (contextual): What opportunities does Modular RAG present, and what foundation does the paper establish for the continued evolution and practical deployment of RAG technologies? — source `text.md`.
- `contextual-10` (contextual): What opportunities does Modular RAG present, and what foundation does the paper establish for the continued evolution and practical deployment of RAG technologies? — source `text.txt`.

## Reproducibility notes

- Pinecone namespaces: `eval-e4eac3957488-naive` and `eval-e4eac3957488-parent`.
- MongoDB collection: `eval_parent_chunks_e4eac3957488`.
- Candidate pool: top 50 vectors before parent deduplication/reranking.
- HyDE model: `openai/gpt-oss-20b`, temperature 0; outputs are cached in `eval/cache/hyde_cache.json`. Cached runs reuse the first-run HyDE duration as the cold-stage latency.
- FlashRank reranking uses the production `ms-marco-MiniLM-L-12-v2` service. Retrieval latency includes query embedding and retrieval; HyDE and reranking are reported separately.
- N=40 is a small, corpus-specific benchmark. Do not present it as a general benchmark or as end-to-end answer correctness.
