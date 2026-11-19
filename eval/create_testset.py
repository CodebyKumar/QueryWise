"""Create a reviewable, evidence-grounded evaluation test set from eval/docs/."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from common import CACHE_DIR, EVAL_DIR, corpus_fingerprint, load_eval_documents, load_json, save_json, sentence_spans, stable_id


TESTSET_PATH = EVAL_DIR / "testset.json"
DRAFT_CACHE_PATH = CACHE_DIR / "testset_generation_cache.json"
TARGETS = {"direct": 15, "paraphrased": 15, "contextual": 10}


def choose_evidence(documents: list[dict[str, str]]) -> list[dict[str, str]]:
    """Create a balanced, deterministic list of sentence and multi-sentence evidence."""
    by_document: dict[str, list[str]] = {doc["source_doc"]: sentence_spans(doc["content"]) for doc in documents}
    candidates: list[dict[str, str]] = []
    positions = defaultdict(int)

    for question_type, target in TARGETS.items():
        for ordinal in range(target):
            document = documents[ordinal % len(documents)]
            spans = by_document[document["source_doc"]]
            if not spans:
                raise ValueError(f"{document['source_doc']} has no usable evidence sentences (minimum 30 characters).")
            offset = positions[document["source_doc"]] % len(spans)
            positions[document["source_doc"]] += 1
            if question_type == "contextual":
                window = spans[offset : min(offset + 3, len(spans))]
                if len(window) < 2:
                    window = spans[max(0, len(spans) - 2) :]
                evidence = " ".join(window)
            else:
                evidence = spans[offset]
            candidates.append(
                {
                    "id": f"{question_type}-{ordinal + 1:02d}",
                    "question_type": question_type,
                    "gold_evidence": evidence,
                    "source_doc": document["source_doc"],
                }
            )
    return candidates


def parse_json_object(value: str) -> dict[str, Any]:
    cleaned = value.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE)
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("The model did not return a JSON object.")
    if not isinstance(parsed.get("question"), str) or not isinstance(parsed.get("gold_answer"), str):
        raise ValueError("The model response is missing question or gold_answer.")
    return parsed


async def generate_item(candidate: dict[str, str], model: str) -> dict[str, str]:
    from service.rag.gemini_service import gemini_service
    from service.rag.groq_service import groq_service

    instructions = {
        "direct": "Ask one direct factual question whose wording may closely follow the evidence.",
        "paraphrased": "Ask one factual question using substantially different wording from the evidence.",
        "contextual": "Ask one question that requires combining information across the supplied multi-sentence evidence.",
    }[candidate["question_type"]]
    prompt = f"""Create one document-grounded QA evaluation example.

{instructions}
Answer only from the evidence. Do not add facts. Return exactly one JSON object with the string fields \"question\" and \"gold_answer\"; no Markdown and no explanation.

Evidence (copy is authoritative):
{candidate['gold_evidence']}
"""
    if "groq" in model.lower() or "llama" in model.lower() or model.lower().startswith(("openai/", "qwen/")):
        response = await groq_service.generate_answer(prompt, model=model, temperature=0)
    else:
        response = await gemini_service.generate_answer(prompt, model=model, temperature=0)
    if not response:
        raise RuntimeError(f"No response while generating {candidate['id']}.")
    generated = parse_json_object(response)
    return {**candidate, "question": generated["question"].strip(), "gold_answer": generated["gold_answer"].strip()}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=os.getenv("EVAL_TESTSET_MODEL", "gemini-2.5-flash"))
    parser.add_argument("--force", action="store_true", help="Regenerate examples instead of using cached drafts.")
    args = parser.parse_args()

    documents = await load_eval_documents()
    corpus_id = corpus_fingerprint(documents)
    cache = load_json(DRAFT_CACHE_PATH, {})
    examples: list[dict[str, str]] = []
    for candidate in choose_evidence(documents):
        cache_key = stable_id("draft", corpus_id, candidate["id"], args.model, candidate["gold_evidence"])
        if cache_key in cache and not args.force:
            examples.append(cache[cache_key])
            continue
        item = await generate_item(candidate, args.model)
        cache[cache_key] = item
        save_json(DRAFT_CACHE_PATH, cache)
        examples.append(item)

    payload = {
        "metadata": {
            "review_status": "needs_human_review",
            "corpus_fingerprint": corpus_id,
            "generator_model": args.model,
            "question_type_targets": TARGETS,
            "review_instructions": "Verify every question, answer, source_doc, and verbatim gold_evidence. Change review_status to approved before running eval/run_eval.py.",
        },
        "examples": examples,
    }
    save_json(TESTSET_PATH, payload)
    print(f"Wrote {len(examples)} review-required examples to {TESTSET_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
