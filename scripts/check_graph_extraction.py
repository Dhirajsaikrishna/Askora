r"""Repeatable privacy-safe script to benchmark graph extraction on a DocumentVersion.

Reads chunks for a `--version-id` or `--job-id` locally, runs `qwen2.5:3b`
extraction + validation, and prints ONLY counts, status breakdowns, warning
counts, and timing estimates (never printing or writing document/chunk text).

Usage (PowerShell):
  .\.venv\Scripts\python.exe scripts\check_graph_extraction.py --version-id <VERSION_ID> --warmup
"""

import argparse
import asyncio
import json
from pathlib import Path
import sys
import time

from neo4j import AsyncGraphDatabase

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.core.config import Settings, get_settings  # noqa: E402
from app.services.graph_extract import extract_and_validate_document_graph  # noqa: E402
from app.services.jobs import (  # noqa: E402
    find_latest_job_by_version_id,
    get_job,
    load_step_artifact,
)
from app.services.ollama_client import chat_completion  # noqa: E402


async def _load_chunks_for_target(
    settings: Settings,
    *,
    version_id: str | None,
    job_id: str | None,
) -> tuple[str, str, list[tuple[str, int, str]]]:
    job = None
    if job_id:
        job = get_job(settings.sqlite_db_path, job_id)
    elif version_id:
        job = find_latest_job_by_version_id(settings.sqlite_db_path, version_id)

    if job is not None:
        raw_chunks = load_step_artifact(settings.job_artifacts_dir, job.job_id, "chunks")
        if raw_chunks:
            return (
                job.doc_id,
                job.version_id,
                [
                    (str(item["chunk_id"]), int(item["page_number"]), str(item["text"]))
                    for item in raw_chunks
                ],
            )

    if not version_id:
        raise ValueError("Could not find saved chunk checkpoint for the specified job/version.")

    if not settings.neo4j_password.strip():
        raise ValueError("NEO4J_PASSWORD is required when falling back to Neo4j chunk loading.")

    driver = AsyncGraphDatabase.driver(
        settings.neo4j_uri,
        auth=(settings.neo4j_user, settings.neo4j_password),
        connection_timeout=settings.neo4j_connect_timeout_seconds,
    )
    try:
        async with driver.session(database=settings.neo4j_database) as session:
            res = await session.run(
                """
                MATCH (d:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion {version_id: $version_id})-[:CONTAINS]->(c:TextChunk)
                RETURN d.doc_id AS doc_id, c.chunk_id AS chunk_id, c.page_number AS page_number, c.text AS text
                ORDER BY c.page_number ASC, c.chunk_index ASC
                """,
                version_id=version_id,
            )
            rows = [dict(r) async for r in res]
    finally:
        await driver.close()

    if not rows:
        raise ValueError(f"No chunks found in Neo4j for version_id={version_id}.")
    doc_id = str(rows[0]["doc_id"])
    return doc_id, version_id, [
        (str(r["chunk_id"]), int(r["page_number"]), str(r["text"])) for r in rows
    ]


async def _run_check(args: argparse.Namespace) -> int:
    settings = get_settings()
    doc_id, version_id, chunks = await _load_chunks_for_target(
        settings,
        version_id=args.version_id,
        job_id=args.job_id,
    )
    if args.max_chunks and args.max_chunks > 0:
        chunks = chunks[: args.max_chunks]

    warmup_seconds = 0.0
    if args.warmup:
        t0 = time.perf_counter()
        await chat_completion(
            [{"role": "user", "content": "Reply with OK."}],
            settings,
            timeout_seconds=settings.ollama_graph_timeout_seconds,
        )
        warmup_seconds = round(time.perf_counter() - t0, 2)

    payload = await extract_and_validate_document_graph(
        chunks=chunks,
        doc_id=doc_id,
        version_id=version_id,
        settings=settings,
    )

    approved_rels = sum(
        1 for r in payload.relations if r.extraction_type == "extracted" and r.review_status == "approved"
    )
    pending_rels = sum(1 for r in payload.relations if r.review_status == "pending_review")

    avg_per_extracted = (
        round(payload.elapsed_seconds / payload.chunks_extracted, 2)
        if payload.chunks_extracted > 0
        else 0.0
    )
    # Projection assumes ~2 chunks/page (100 chunks for 50 pages) with observed pre-filter skip ratio.
    skip_ratio = (
        payload.chunks_skipped / payload.chunks_total
        if payload.chunks_total > 0
        else 0.0
    )
    projected_extracted_in_50p = round(100.0 * (1.0 - skip_ratio), 1)
    projected_50p_minutes = round((projected_extracted_in_50p * avg_per_extracted) / 60.0, 2)

    summary = {
        "version_id": version_id,
        "chunks_total": payload.chunks_total,
        "chunks_skipped_prefilter": payload.chunks_skipped,
        "chunks_extracted": payload.chunks_extracted,
        "entities_count": len(payload.entities),
        "relations_total": len(payload.relations),
        "relations_extracted_approved": approved_rels,
        "relations_pending_review": pending_rels,
        "warnings_count": len(payload.warnings),
        "warmup_seconds": warmup_seconds,
        "extraction_elapsed_seconds": payload.elapsed_seconds,
        "avg_seconds_per_extracted_chunk": avg_per_extracted,
        "projected_50_page_assumption": "100 chunks (~2/page) at observed skip ratio",
        "projected_50_page_minutes": projected_50p_minutes,
    }
    print(json.dumps(summary, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Privacy-safe graph extraction timing & quality summary for a DocumentVersion."
    )
    parser.add_argument("--version-id", default=None, help="DocumentVersion ID to inspect")
    parser.add_argument("--job-id", default=None, help="Ingestion job ID with saved chunks.json")
    parser.add_argument("--warmup", action="store_true", help="Run a tiny warm-up call before timing")
    parser.add_argument("--max-chunks", type=int, default=0, help="Optional cap on chunks to test")
    args = parser.parse_args()

    if not args.version_id and not args.job_id:
        print("Error: specify either --version-id or --job-id.")
        return 1

    try:
        return asyncio.run(_run_check(args))
    except Exception as exc:
        print(f"Graph extraction check failed: {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
