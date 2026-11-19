"""Shared utilities for the isolated RAG evaluation harness."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import random
import re
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar


EVAL_DIR = Path(__file__).resolve().parent
REPO_DIR = EVAL_DIR.parent
API_DIR = REPO_DIR / "api"
DOCS_DIR = EVAL_DIR / "docs"
CACHE_DIR = EVAL_DIR / "cache"
SUPPORTED_SUFFIXES = {".pdf", ".docx", ".html", ".md", ".txt"}

if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

T = TypeVar("T")


def ensure_directories() -> None:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_text(value: str) -> str:
    """Case- and whitespace-insensitive comparison required by this evaluation."""
    return re.sub(r"\s+", " ", value or "").strip().casefold()


def stable_id(prefix: str, *parts: str) -> str:
    material = "\x1f".join(parts)
    return f"{prefix}_{sha256_text(material)[:32]}"


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def save_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    temporary.replace(path)


async def retry_async(
    operation: Callable[[], Awaitable[T]],
    *,
    description: str,
    attempts: int = 5,
    base_delay_seconds: float = 1.0,
) -> T:
    """Retry transient provider errors with exponential backoff and small jitter."""
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            return await operation()
        except Exception as exc:  # providers expose different transient exception types
            last_error = exc
            if attempt == attempts - 1:
                break
            delay = base_delay_seconds * (2**attempt) + random.uniform(0, 0.25)
            await asyncio.sleep(delay)
    raise RuntimeError(f"{description} failed after {attempts} attempts: {last_error}") from last_error


async def load_eval_documents() -> list[dict[str, str]]:
    """Extract documents through the same file-processing service as uploads."""
    ensure_directories()
    files = sorted(
        path for path in DOCS_DIR.iterdir()
        if path.is_file() and path.name != ".gitkeep" and path.suffix.lower() in SUPPORTED_SUFFIXES
    )
    if not files:
        raise FileNotFoundError(
            "No evaluation documents found. Add 3–5 .pdf, .docx, .html, .md, or .txt files to eval/docs/."
        )
    if not 3 <= len(files) <= 5:
        raise ValueError(f"Expected 3–5 evaluation documents; found {len(files)} in {DOCS_DIR}.")

    from fastapi import UploadFile
    from service.features.file_processing_service import file_processing_service

    documents: list[dict[str, str]] = []
    for path in files:
        upload = UploadFile(filename=path.name, file=io.BytesIO(path.read_bytes()))
        extracted = await file_processing_service.extract_text_from_file(upload)
        content = extracted["content"].strip()
        if not content:
            raise ValueError(f"No extractable text found in {path.name}.")
        documents.append(
            {
                "source_doc": path.name,
                "title": extracted.get("title") or path.stem,
                "content": content,
            }
        )
    return documents


def corpus_fingerprint(documents: list[dict[str, str]]) -> str:
    material = "\n".join(
        f"{doc['source_doc']}\n{sha256_text(DOCS_DIR.joinpath(doc['source_doc']).read_bytes().hex())}"
        for doc in sorted(documents, key=lambda item: item["source_doc"])
    )
    return sha256_text(material)


def sentence_spans(text: str) -> list[str]:
    """Conservative sentence splitting for selecting verbatim evidence spans."""
    values = re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", text).strip())
    return [value.strip() for value in values if len(value.strip()) >= 30]
