"""Resumable background ingestion worker with per-step checkpoints.

Pipeline steps saved to SQLite + JSON artifacts:
  UPLOADED -> VALIDATED -> EXTRACTED -> CHUNKED -> EMBEDDED -> GRAPHED -> PENDING_REVIEW
  (then admin Go-Live approval transaction moves it to ACTIVE).
On failure at any step, status becomes `FAILED(<step>)` while preserving
`last_completed_step` and per-chunk graph checkpoints so resume never repeats finished work.
"""

from dataclasses import asdict
from datetime import datetime, timezone
import logging

from app.core.config import Settings
from app.core.errors import AppError
from app.db.neo4j_repo import ChunkRecord, store_document_version
from app.services.graph_extract import (
    DocumentGraphPayload,
    extract_and_validate_document_graph,
)
from app.services.jobs import (
    IngestionJobRecord,
    STEP_ORDER,
    get_job,
    load_step_artifact,
    mark_job_failed,
    save_step_artifact,
    update_job_stage,
)
from app.services.ollama_client import embed_texts
from app.services.pdf_ingest import (
    ExtractedPage,
    PreparedChunk,
    build_document_chunks,
    deserialize_extracted_pages,
    extract_document_pages,
    read_stored_pdf_bytes,
    serialize_extracted_pages,
    strip_repeated_headers_and_footers,
    validate_pdf_bytes_and_structure,
)

logger = logging.getLogger(__name__)


def _step_rank(step: str) -> int:
    try:
        return STEP_ORDER.index(step)
    except ValueError:
        return 0


async def run_ingestion_job(job_id: str, settings: Settings) -> IngestionJobRecord:
    """Execute or resume a document ingestion job from its last completed step."""
    job = get_job(settings.sqlite_db_path, job_id)
    if job is None:
        raise AppError(status_code=404, code="JOB_NOT_FOUND", message="Ingestion job not found.")

    if job.status in {"PENDING_REVIEW", "ACTIVE", "SUPERSEDED", "RETIRED"}:
        return job

    db_path = settings.sqlite_db_path
    artifacts_dir = settings.job_artifacts_dir
    current_step = "VALIDATED"

    try:
        file_bytes: bytes | None = None

        # --- Step 1: VALIDATED ---
        if _step_rank(job.last_completed_step) < _step_rank("VALIDATED"):
            current_step = "VALIDATED"
            file_bytes = read_stored_pdf_bytes(settings.upload_dir, job.stored_filename)
            page_count = validate_pdf_bytes_and_structure(file_bytes)
            job = update_job_stage(
                db_path,
                job_id,
                status="VALIDATED",
                last_completed_step="VALIDATED",
                page_count=page_count,
            )

        # --- Step 2: EXTRACTED (digital text, tables, OCR, header/footer removal) ---
        extracted_raw = load_step_artifact(artifacts_dir, job_id, "extracted")
        if _step_rank(job.last_completed_step) < _step_rank("EXTRACTED") or extracted_raw is None:
            current_step = "EXTRACTED"
            if file_bytes is None:
                file_bytes = read_stored_pdf_bytes(settings.upload_dir, job.stored_filename)
            page_count, extracted_pages = await extract_document_pages(file_bytes, settings)
            cleaned_pages = strip_repeated_headers_and_footers(extracted_pages)
            ocr_pages = [p.page_number for p in cleaned_pages if p.used_ocr]
            low_conf_pages = [p.page_number for p in cleaned_pages if p.low_confidence]
            save_step_artifact(
                artifacts_dir,
                job_id,
                "extracted",
                serialize_extracted_pages(cleaned_pages),
            )
            job = update_job_stage(
                db_path,
                job_id,
                status="EXTRACTED",
                last_completed_step="EXTRACTED",
                page_count=page_count,
                ocr_pages=ocr_pages,
                low_confidence_pages=low_conf_pages,
                needs_review=bool(low_conf_pages),
            )
        else:
            cleaned_pages = deserialize_extracted_pages(extracted_raw)

        # --- Step 3: CHUNKED ---
        chunks_raw = load_step_artifact(artifacts_dir, job_id, "chunks")
        if _step_rank(job.last_completed_step) < _step_rank("CHUNKED") or chunks_raw is None:
            current_step = "CHUNKED"
            prepared_chunks = build_document_chunks(
                cleaned_pages,
                version_id=job.version_id,
                settings=settings,
            )
            if not prepared_chunks:
                raise AppError(
                    status_code=422,
                    code="EMPTY_PDF",
                    message="No text chunks could be produced from the PDF.",
                )
            save_step_artifact(
                artifacts_dir,
                job_id,
                "chunks",
                [asdict(c) for c in prepared_chunks],
            )
            job = update_job_stage(
                db_path,
                job_id,
                status="CHUNKED",
                last_completed_step="CHUNKED",
                chunk_count=len(prepared_chunks),
            )
        else:
            prepared_chunks = [PreparedChunk(**item) for item in chunks_raw]

        # --- Step 4: EMBEDDED ---
        embeddings_raw = load_step_artifact(artifacts_dir, job_id, "embeddings")
        if (
            _step_rank(job.last_completed_step) < _step_rank("EMBEDDED")
            or embeddings_raw is None
            or len(embeddings_raw) != len(prepared_chunks)
        ):
            current_step = "EMBEDDED"
            embeddings = await embed_texts([c.text for c in prepared_chunks], settings)
            save_step_artifact(artifacts_dir, job_id, "embeddings", embeddings)
            job = update_job_stage(
                db_path,
                job_id,
                status="EMBEDDED",
                last_completed_step="EMBEDDED",
            )
        else:
            embeddings = embeddings_raw

        # --- Step 5: GRAPHED (structured entity/relation extraction with per-chunk checkpoints) ---
        graphed_raw = load_step_artifact(artifacts_dir, job_id, "graphed")
        if _step_rank(job.last_completed_step) < _step_rank("GRAPHED") or graphed_raw is None:
            current_step = "GRAPHED"
            chunk_cache: dict[str, dict] = (
                load_step_artifact(artifacts_dir, job_id, "graphed_chunks") or {}
            )
            update_job_stage(
                db_path,
                job_id,
                status=job.status,
                last_completed_step=job.last_completed_step,
                graph_chunks_done=len(chunk_cache),
                graph_chunks_total=len(prepared_chunks),
            )

            def _on_chunk_progress(
                chunk_id: str,
                entry: dict | None,
                done_count: int,
                total_count: int,
                skipped_count: int,
            ) -> None:
                if entry is not None:
                    chunk_cache[chunk_id] = entry
                    save_step_artifact(artifacts_dir, job_id, "graphed_chunks", chunk_cache)
                update_job_stage(
                    db_path,
                    job_id,
                    status=job.status,
                    last_completed_step=job.last_completed_step,
                    graph_chunks_done=done_count,
                    graph_chunks_total=total_count,
                    graph_chunks_skipped=skipped_count,
                )

            graph_payload = await extract_and_validate_document_graph(
                chunks=[(c.chunk_id, c.page_number, c.text) for c in prepared_chunks],
                doc_id=job.doc_id,
                version_id=job.version_id,
                settings=settings,
                existing_chunk_results=chunk_cache,
                on_chunk_done=_on_chunk_progress,
            )
            save_step_artifact(artifacts_dir, job_id, "graphed", graph_payload.to_dict())
            job = update_job_stage(
                db_path,
                job_id,
                status="GRAPHED",
                last_completed_step="GRAPHED",
                graph_entities_count=len(graph_payload.entities),
                graph_relations_count=len(graph_payload.relations),
                graph_warnings=len(graph_payload.warnings),
                graph_warning_messages=graph_payload.warnings[:20],
                graph_chunks_done=graph_payload.chunks_total,
                graph_chunks_total=graph_payload.chunks_total,
                graph_chunks_skipped=graph_payload.chunks_skipped,
            )
        else:
            graph_payload = DocumentGraphPayload.from_dict(graphed_raw)

        # --- Step 6: PENDING_REVIEW (idempotent Neo4j MERGE; hidden until admin approves) ---
        current_step = "PENDING_REVIEW"
        chunk_records = [
            ChunkRecord(
                chunk_id=chunk.chunk_id,
                page_number=chunk.page_number,
                chunk_index=chunk.chunk_index,
                text=chunk.text,
                text_hash=chunk.text_hash,
                embedding=vec,
            )
            for chunk, vec in zip(prepared_chunks, embeddings, strict=True)
        ]

        _already_existed, stored_count = await store_document_version(
            settings=settings,
            doc_id=job.doc_id,
            title=job.title,
            original_filename=job.original_filename,
            stored_filename=job.stored_filename,
            version_id=job.version_id,
            version_label=job.version_label,
            category=job.category,
            page_count=job.page_count,
            uploaded_by=job.uploaded_by,
            uploaded_at=datetime.now(timezone.utc).isoformat(),
            chunks=chunk_records,
            effective_date=job.effective_date or "",
            academic_year=job.academic_year,
            applicable_programs=job.applicable_programs,
            needs_review=job.needs_review,
            initial_status="PENDING_REVIEW",
            graph_payload=graph_payload,
        )

        job = update_job_stage(
            db_path,
            job_id,
            status="PENDING_REVIEW",
            last_completed_step="PENDING_REVIEW",
            chunk_count=stored_count,
        )
        logger.info(
            "Ingestion job completed",
            extra={
                "context": {
                    "job_id": job_id,
                    "doc_id": job.doc_id[:12],
                    "chunk_count": stored_count,
                    "ocr_pages": len(job.ocr_pages),
                    "needs_review": job.needs_review,
                }
            },
        )
        return job

    except AppError as exc:
        logger.warning(
            "Ingestion job failed at %s: %s",
            current_step,
            exc.code,
            extra={"context": {"job_id": job_id}},
        )
        return mark_job_failed(
            db_path,
            job_id,
            failed_step=current_step,
            error_message=exc.message,
        )
    except Exception as exc:
        logger.exception(
            "Unexpected error in ingestion job at %s: %s",
            current_step,
            type(exc).__name__,
            extra={"context": {"job_id": job_id}},
        )
        return mark_job_failed(
            db_path,
            job_id,
            failed_step=current_step,
            error_message=f"Internal error during {current_step}.",
        )
