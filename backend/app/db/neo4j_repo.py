"""Parameterized Neo4j repository for versioning, atomic go-live, and hybrid retrieval.

All Cypher queries strictly use `$parameter` bindings — user text is never
concatenated into Cypher strings.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import logging
import re

from neo4j import AsyncGraphDatabase
from neo4j.exceptions import AuthError, Neo4jError, ServiceUnavailable

from app.core.config import Settings
from app.core.errors import AppError
from app.db.neo4j_graph import write_version_graph_in_session
from app.db.neo4j_schema import ensure_neo4j_schema
from app.services.graph_extract import DocumentGraphPayload
from app.services.health import retry_with_backoff
from app.services.numerals import expand_contextual_numeral_equivalents

logger = logging.getLogger(__name__)

# Lucene reserved operators/syntax characters escaped before full-text query.
_LUCENE_SPECIAL_RE = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')
_WORD_RE = re.compile(r"[A-Za-z0-9%.]+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "of",
        "on",
        "or",
        "should",
        "tell",
        "that",
        "the",
        "their",
        "there",
        "this",
        "to",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
    }
)


@dataclass(frozen=True)
class ChunkRecord:
    """Chunk payload to write into Neo4j."""

    chunk_id: str
    page_number: int
    chunk_index: int
    text: str
    text_hash: str
    embedding: list[float]


@dataclass(frozen=True)
class RetrievedChunk:
    """Chunk returned from Neo4j hybrid retrieval with provenance and governance metadata."""

    chunk_id: str
    doc_id: str
    document_name: str
    version_id: str
    version_label: str
    page_number: int
    chunk_index: int
    text: str
    vector_score: float
    keyword_score: float
    rrf_score: float
    category: str = "general"
    effective_date: str = ""
    academic_year: str = "ALL"
    applicable_programs: tuple[str, ...] = ("ALL",)
    from_graph: bool = False


@dataclass(frozen=True)
class DocumentVersionRecord:
    """Governance and lifecycle metadata for a single DocumentVersion in Neo4j."""

    doc_id: str
    document_name: str
    version_id: str
    version_label: str
    category: str
    status: str
    effective_date: str
    academic_year: str
    applicable_programs: list[str]
    page_count: int
    chunk_count: int
    needs_review: bool
    uploaded_by: str
    uploaded_at: str
    graph_entities_count: int = 0
    graph_relations_count: int = 0
    graph_warnings: int = 0
    graph_warning_messages: list[str] = field(default_factory=list)
    approved_by: str | None = None
    approved_at: str | None = None
    superseded_by: str | None = None
    retired_by: str | None = None
    retired_at: str | None = None
    retirement_reason: str | None = None
    reactivated_by: str | None = None
    reactivated_at: str | None = None
    reactivation_reason: str | None = None


def _row_to_version_record(row: dict, *, status_override: str | None = None, approved_by_override: str | None = None, approved_at_override: str | None = None) -> DocumentVersionRecord:
    return DocumentVersionRecord(
        doc_id=str(row["doc_id"]),
        document_name=str(row["document_name"]),
        version_id=str(row["version_id"]),
        version_label=str(row["version_label"]),
        category=str(row["category"]),
        status=status_override or str(row["status"]),
        effective_date=str(row["effective_date"]),
        academic_year=str(row["academic_year"]),
        applicable_programs=list(row["applicable_programs"]),
        page_count=int(row["page_count"]),
        chunk_count=int(row["chunk_count"]),
        needs_review=bool(row["needs_review"]),
        uploaded_by=str(row["uploaded_by"]),
        uploaded_at=str(row["uploaded_at"]),
        graph_entities_count=int(row.get("graph_entities_count") or 0),
        graph_relations_count=int(row.get("graph_relations_count") or 0),
        graph_warnings=int(row.get("graph_warnings") or 0),
        graph_warning_messages=[str(w) for w in (row.get("graph_warning_messages") or [])],
        approved_by=approved_by_override if approved_by_override is not None else row.get("approved_by"),
        approved_at=approved_at_override if approved_at_override is not None else row.get("approved_at"),
        superseded_by=row.get("superseded_by"),
        retired_by=row.get("retired_by"),
        retired_at=row.get("retired_at"),
        retirement_reason=row.get("retirement_reason"),
        reactivated_by=row.get("reactivated_by"),
        reactivated_at=row.get("reactivated_at"),
        reactivation_reason=row.get("reactivation_reason"),
    )


# Small transparent synonym map for common university wording differences.
_KEYWORD_SYNONYMS: dict[str, tuple[str, ...]] = {
    "girl": ("ladies", "women", "female"),
    "girls": ("ladies", "women", "female"),
    "lady": ("ladies", "girls", "women"),
    "ladies": ("girls", "women", "female"),
    "woman": ("ladies", "women", "girls"),
    "women": ("ladies", "girls", "female"),
    "boy": ("gents", "men", "male"),
    "boys": ("gents", "men", "male"),
    "gents": ("boys", "men", "male"),
    "vacant": ("pending", "room", "available", "booking"),
    "vacancy": ("pending", "room", "available", "booking"),
    "available": ("pending", "room", "booking"),
    "free": ("pending", "room", "available"),
    "hostel": ("residence", "room", "booking"),
}


def build_safe_lucene_query(user_question: str) -> str:
    """Extract meaningful tokens and escape Lucene syntax for Neo4j full-text search."""
    tokens = _WORD_RE.findall(user_question)
    keywords = [
        token
        for token in tokens
        if token.lower() not in _STOPWORDS and len(token) >= 2
    ]
    seen_lower = {k.lower() for k in keywords}
    for numeral_token in expand_contextual_numeral_equivalents(user_question):
        if numeral_token.lower() not in seen_lower:
            seen_lower.add(numeral_token.lower())
            keywords.append(numeral_token)
    for token in list(keywords):
        for synonym in _KEYWORD_SYNONYMS.get(token.lower(), ()):
            if synonym not in seen_lower:
                seen_lower.add(synonym)
                keywords.append(synonym)
    if not keywords:
        return ""
    escaped = [_LUCENE_SPECIAL_RE.sub(r"\\\1", token) for token in keywords[:20]]
    return " OR ".join(escaped)


def _open_driver(settings: Settings):
    if not settings.neo4j_password.strip():
        raise AppError(
            status_code=503,
            code="NEO4J_UNAVAILABLE",
            message="Neo4j database is not configured.",
        )
    return AsyncGraphDatabase.driver(
        settings.neo4j_uri,
        auth=(settings.neo4j_user, settings.neo4j_password),
        connection_timeout=settings.neo4j_connect_timeout_seconds,
    )


async def store_document_version(
    *,
    settings: Settings,
    doc_id: str,
    title: str,
    original_filename: str,
    stored_filename: str,
    version_id: str,
    version_label: str,
    category: str,
    page_count: int,
    uploaded_by: str,
    uploaded_at: str,
    chunks: list[ChunkRecord],
    effective_date: str = "",
    academic_year: str = "ALL",
    applicable_programs: list[str] | None = None,
    needs_review: bool = False,
    initial_status: str = "PENDING_REVIEW",
    graph_payload: DocumentGraphPayload | None = None,
) -> tuple[bool, int]:
    """Persist SourceDocument, DocumentVersion, and TextChunk nodes idempotently via MERGE.

    New versions start as `PENDING_REVIEW` so they remain invisible to students
    until validation passes and an admin executes the Go-Live approval transaction.
    """
    driver = _open_driver(settings)
    programs = applicable_programs or ["ALL"]
    eff_date = effective_date or date.today().isoformat()
    chunk_dicts = [
        {
            "chunk_id": chunk.chunk_id,
            "page_number": chunk.page_number,
            "chunk_index": chunk.chunk_index,
            "text": chunk.text,
            "text_hash": chunk.text_hash,
            "embedding": chunk.embedding,
        }
        for chunk in chunks
    ]
    keep_chunk_ids = [chunk.chunk_id for chunk in chunks]

    async def _write() -> tuple[bool, int]:
        await ensure_neo4j_schema(driver, settings)
        async with driver.session(database=settings.neo4j_database) as session:
            existing_res = await session.run(
                "MATCH (d:SourceDocument {doc_id: $doc_id}) RETURN d.doc_id AS doc_id",
                doc_id=doc_id,
            )
            already_existed = (await existing_res.single()) is not None

            await session.run(
                """
                MERGE (d:SourceDocument {doc_id: $doc_id})
                ON CREATE SET
                    d.title = $title,
                    d.category = $category,
                    d.created_at = $uploaded_at
                ON MATCH SET
                    d.title = $title,
                    d.category = $category

                MERGE (v:DocumentVersion {version_id: $version_id})
                ON CREATE SET
                    v.version_label = $version_label,
                    v.status = $initial_status,
                    v.category = $category,
                    v.effective_date = $effective_date,
                    v.academic_year = $academic_year,
                    v.applicable_programs = $applicable_programs,
                    v.validation_passed = true,
                    v.needs_review = $needs_review,
                    v.original_filename = $original_filename,
                    v.stored_filename = $stored_filename,
                    v.page_count = $page_count,
                    v.uploaded_by = $uploaded_by,
                    v.uploaded_at = $uploaded_at,
                    v.graph_entities_count = $graph_entities_count,
                    v.graph_relations_count = $graph_relations_count,
                    v.graph_warnings = $graph_warnings,
                    v.graph_warning_messages = $graph_warning_messages
                ON MATCH SET
                    v.status = coalesce(v.status, $initial_status),
                    v.category = $category,
                    v.effective_date = $effective_date,
                    v.academic_year = $academic_year,
                    v.applicable_programs = $applicable_programs,
                    v.validation_passed = true,
                    v.needs_review = $needs_review,
                    v.page_count = $page_count,
                    v.graph_entities_count = $graph_entities_count,
                    v.graph_relations_count = $graph_relations_count,
                    v.graph_warnings = $graph_warnings,
                    v.graph_warning_messages = $graph_warning_messages

                MERGE (d)-[:HAS_VERSION]->(v)

                WITH v
                UNWIND $chunks AS item
                MERGE (c:TextChunk {chunk_id: item.chunk_id})
                ON CREATE SET
                    c.page_number = item.page_number,
                    c.chunk_index = item.chunk_index,
                    c.text = item.text,
                    c.text_hash = item.text_hash,
                    c.embedding = item.embedding
                ON MATCH SET
                    c.text = item.text,
                    c.embedding = item.embedding
                MERGE (v)-[:CONTAINS]->(c)

                WITH v
                MATCH (v)-[:CONTAINS]->(stale:TextChunk)
                WHERE NOT stale.chunk_id IN $keep_chunk_ids
                DETACH DELETE stale
                """,
                doc_id=doc_id,
                title=title,
                category=category,
                uploaded_at=uploaded_at,
                version_id=version_id,
                version_label=version_label,
                initial_status=initial_status,
                effective_date=eff_date,
                academic_year=academic_year,
                applicable_programs=programs,
                needs_review=needs_review,
                original_filename=original_filename,
                stored_filename=stored_filename,
                page_count=page_count,
                uploaded_by=uploaded_by,
                chunks=chunk_dicts,
                keep_chunk_ids=keep_chunk_ids,
                graph_entities_count=len(graph_payload.entities) if graph_payload else 0,
                graph_relations_count=len(graph_payload.relations) if graph_payload else 0,
                graph_warnings=len(graph_payload.warnings) if graph_payload else 0,
                graph_warning_messages=list(graph_payload.warnings[:20]) if graph_payload else [],
            )
            if graph_payload is not None:
                await write_version_graph_in_session(
                    session,
                    version_id=version_id,
                    graph_payload=graph_payload,
                )
            return already_existed, len(chunk_dicts)

    try:
        return await retry_with_backoff(
            lambda: asyncio.wait_for(_write(), timeout=30.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AuthError as exc:
        logger.warning("Neo4j authentication failed during write.")
        raise AppError(
            status_code=503,
            code="NEO4J_UNAVAILABLE",
            message="Neo4j database authentication failed.",
        ) from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable during document write: %s", type(exc).__name__)
        raise AppError(
            status_code=503,
            code="NEO4J_UNAVAILABLE",
            message="Neo4j database is currently unavailable.",
        ) from exc
    finally:
        await driver.close()


async def approve_version_go_live(
    *,
    settings: Settings,
    version_id: str,
    admin_username: str,
    supersedes_version_id: str | None = None,
    acknowledge_low_confidence: bool = False,
) -> DocumentVersionRecord:
    """Atomically activate a PENDING_REVIEW version and mark any replaced version SUPERSEDED.

    Runs inside ONE Neo4j write transaction so partial activation is impossible.
    """
    if supersedes_version_id and supersedes_version_id == version_id:
        raise AppError(
            status_code=422,
            code="INVALID_SUPERSEDE_TARGET",
            message="A version cannot supersede itself.",
        )

    driver = _open_driver(settings)
    now_iso = datetime.now(timezone.utc).isoformat()

    async def _go_live() -> DocumentVersionRecord:
        async with driver.session(database=settings.neo4j_database) as session:
            async with await session.begin_transaction() as tx:
                res = await tx.run(
                    """
                    MATCH (d:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion {version_id: $version_id})
                    OPTIONAL MATCH (v)-[:CONTAINS]->(c:TextChunk)
                    RETURN d.doc_id AS doc_id,
                           d.title AS document_name,
                           v.version_id AS version_id,
                           v.version_label AS version_label,
                           coalesce(v.category, d.category, 'general') AS category,
                           v.status AS status,
                           coalesce(v.effective_date, '') AS effective_date,
                           coalesce(v.academic_year, 'ALL') AS academic_year,
                           coalesce(v.applicable_programs, ['ALL']) AS applicable_programs,
                           coalesce(v.page_count, 0) AS page_count,
                           count(c) AS chunk_count,
                           coalesce(v.validation_passed, false) AS validation_passed,
                           coalesce(v.needs_review, false) AS needs_review,
                           coalesce(v.uploaded_by, '') AS uploaded_by,
                           coalesce(v.uploaded_at, '') AS uploaded_at,
                           coalesce(v.graph_entities_count, 0) AS graph_entities_count,
                           coalesce(v.graph_relations_count, 0) AS graph_relations_count,
                           coalesce(v.graph_warnings, 0) AS graph_warnings,
                           coalesce(v.graph_warning_messages, []) AS graph_warning_messages
                    """,
                    version_id=version_id,
                )
                row = await res.single()
                if row is None:
                    raise AppError(
                        status_code=404,
                        code="VERSION_NOT_FOUND",
                        message="Document version not found.",
                    )

                if row["status"] == "ACTIVE":
                    raise AppError(
                        status_code=409,
                        code="VERSION_ALREADY_ACTIVE",
                        message="This document version is already ACTIVE.",
                    )
                if row["status"] != "PENDING_REVIEW":
                    raise AppError(
                        status_code=409,
                        code="INVALID_STATUS_TRANSITION",
                        message=f"Only PENDING_REVIEW versions can go live (current status: {row['status']}).",
                    )
                if not bool(row["validation_passed"]) or int(row["chunk_count"]) == 0:
                    raise AppError(
                        status_code=422,
                        code="VALIDATION_NOT_PASSED",
                        message="Version cannot go live without passing validation and having indexed chunks.",
                    )
                if bool(row["needs_review"]) and not acknowledge_low_confidence:
                    raise AppError(
                        status_code=422,
                        code="LOW_CONFIDENCE_REVIEW_REQUIRED",
                        message=(
                            "This version contains low-confidence OCR pages. "
                            "Set acknowledge_low_confidence=true after reviewing."
                        ),
                    )

                if supersedes_version_id:
                    old_res = await tx.run(
                        """
                        MATCH (old_v:DocumentVersion {version_id: $old_id})
                        RETURN old_v.status AS status
                        """,
                        old_id=supersedes_version_id,
                    )
                    old_row = await old_res.single()
                    if old_row is None:
                        raise AppError(
                            status_code=404,
                            code="SUPERSEDED_VERSION_NOT_FOUND",
                            message="The version selected to be superseded does not exist.",
                        )
                    if old_row["status"] != "ACTIVE":
                        raise AppError(
                            status_code=409,
                            code="INVALID_SUPERSEDE_TARGET",
                            message=(
                                "Only an ACTIVE version can be superseded "
                                f"(target status: {old_row['status']})."
                            ),
                        )

                    await tx.run(
                        """
                        MATCH (new_v:DocumentVersion {version_id: $new_id})
                        MATCH (old_v:DocumentVersion {version_id: $old_id})
                        SET old_v.status = 'SUPERSEDED',
                            old_v.superseded_at = $now,
                            old_v.superseded_by = $new_id
                        MERGE (new_v)-[r:SUPERSEDES]->(old_v)
                        SET r.confirmed_by = $admin,
                            r.confirmed_at = $now
                        """,
                        new_id=version_id,
                        old_id=supersedes_version_id,
                        now=now_iso,
                        admin=admin_username,
                    )

                await tx.run(
                    """
                    MATCH (v:DocumentVersion {version_id: $version_id})
                    SET v.status = 'ACTIVE',
                        v.approved_by = $admin,
                        v.approved_at = $now
                    """,
                    version_id=version_id,
                    admin=admin_username,
                    now=now_iso,
                )
                await tx.commit()

                return _row_to_version_record(
                    dict(row),
                    status_override="ACTIVE",
                    approved_by_override=admin_username,
                    approved_at_override=now_iso,
                )

    try:
        return await retry_with_backoff(
            lambda: asyncio.wait_for(_go_live(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AppError:
        raise
    except AuthError as exc:
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database authentication failed.") from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable during go-live: %s", type(exc).__name__)
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database is currently unavailable.") from exc
    finally:
        await driver.close()


async def retire_document_version(
    *,
    settings: Settings,
    version_id: str,
    admin_username: str,
    reason: str = "Withdrawn by administrator",
) -> DocumentVersionRecord:
    """Withdraw an ACTIVE or PENDING_REVIEW version by marking it RETIRED."""
    driver = _open_driver(settings)
    now_iso = datetime.now(timezone.utc).isoformat()

    async def _retire() -> DocumentVersionRecord:
        async with driver.session(database=settings.neo4j_database) as session:
            res = await session.run(
                """
                MATCH (d:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion {version_id: $version_id})
                OPTIONAL MATCH (v)-[:CONTAINS]->(c:TextChunk)
                WITH d, v, count(c) AS chunk_count
                SET v.status = 'RETIRED',
                    v.retired_by = $admin,
                    v.retired_at = $now,
                    v.retirement_reason = $reason
                RETURN d.doc_id AS doc_id,
                       d.title AS document_name,
                       v.version_id AS version_id,
                       v.version_label AS version_label,
                       coalesce(v.category, d.category, 'general') AS category,
                       v.status AS status,
                       coalesce(v.effective_date, '') AS effective_date,
                       coalesce(v.academic_year, 'ALL') AS academic_year,
                       coalesce(v.applicable_programs, ['ALL']) AS applicable_programs,
                       coalesce(v.page_count, 0) AS page_count,
                       chunk_count,
                       coalesce(v.needs_review, false) AS needs_review,
                       coalesce(v.uploaded_by, '') AS uploaded_by,
                       coalesce(v.uploaded_at, '') AS uploaded_at,
                       coalesce(v.graph_entities_count, 0) AS graph_entities_count,
                       coalesce(v.graph_relations_count, 0) AS graph_relations_count,
                       coalesce(v.graph_warnings, 0) AS graph_warnings,
                       coalesce(v.graph_warning_messages, []) AS graph_warning_messages,
                       v.approved_by AS approved_by,
                       v.approved_at AS approved_at,
                       v.superseded_by AS superseded_by,
                       v.retired_by AS retired_by,
                       v.retired_at AS retired_at,
                       v.retirement_reason AS retirement_reason,
                       v.reactivated_by AS reactivated_by,
                       v.reactivated_at AS reactivated_at,
                       v.reactivation_reason AS reactivation_reason
                """,
                version_id=version_id,
                admin=admin_username,
                now=now_iso,
                reason=reason[:240],
            )
            row = await res.single()
            if row is None:
                raise AppError(404, "VERSION_NOT_FOUND", "Document version not found.")
            return _row_to_version_record(dict(row))

    try:
        return await retry_with_backoff(
            lambda: asyncio.wait_for(_retire(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AppError:
        raise
    except AuthError as exc:
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database authentication failed.") from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable during retire: %s", type(exc).__name__)
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database is currently unavailable.") from exc
    finally:
        await driver.close()


async def reactivate_document_version(
    *,
    settings: Settings,
    version_id: str,
    admin_username: str,
    reason: str = "Reactivated by administrator",
    acknowledge_low_confidence: bool = False,
) -> DocumentVersionRecord:
    """Restore a RETIRED version back to ACTIVE while keeping prior retirement audit metadata."""
    driver = _open_driver(settings)
    now_iso = datetime.now(timezone.utc).isoformat()

    async def _reactivate() -> DocumentVersionRecord:
        async with driver.session(database=settings.neo4j_database) as session:
            async with await session.begin_transaction() as tx:
                res = await tx.run(
                    """
                    MATCH (d:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion {version_id: $version_id})
                    OPTIONAL MATCH (v)-[:CONTAINS]->(c:TextChunk)
                    RETURN d.doc_id AS doc_id,
                           d.title AS document_name,
                           v.version_id AS version_id,
                           v.version_label AS version_label,
                           coalesce(v.category, d.category, 'general') AS category,
                           v.status AS status,
                           coalesce(v.effective_date, '') AS effective_date,
                           coalesce(v.academic_year, 'ALL') AS academic_year,
                           coalesce(v.applicable_programs, ['ALL']) AS applicable_programs,
                           coalesce(v.page_count, 0) AS page_count,
                           count(c) AS chunk_count,
                           coalesce(v.validation_passed, false) AS validation_passed,
                           coalesce(v.needs_review, false) AS needs_review,
                           coalesce(v.uploaded_by, '') AS uploaded_by,
                           coalesce(v.uploaded_at, '') AS uploaded_at,
                           coalesce(v.graph_entities_count, 0) AS graph_entities_count,
                           coalesce(v.graph_relations_count, 0) AS graph_relations_count,
                           coalesce(v.graph_warnings, 0) AS graph_warnings,
                           coalesce(v.graph_warning_messages, []) AS graph_warning_messages,
                           v.approved_by AS approved_by,
                           v.approved_at AS approved_at,
                           v.superseded_by AS superseded_by,
                           v.retired_by AS retired_by,
                           v.retired_at AS retired_at,
                           v.retirement_reason AS retirement_reason,
                           v.reactivated_by AS reactivated_by,
                           v.reactivated_at AS reactivated_at,
                           v.reactivation_reason AS reactivation_reason
                    """,
                    version_id=version_id,
                )
                row = await res.single()
                if row is None:
                    raise AppError(404, "VERSION_NOT_FOUND", "Document version not found.")

                if row["status"] == "ACTIVE":
                    raise AppError(
                        status_code=409,
                        code="VERSION_ALREADY_ACTIVE",
                        message="This document version is already ACTIVE.",
                    )
                if row["status"] != "RETIRED":
                    raise AppError(
                        status_code=409,
                        code="INVALID_STATUS_TRANSITION",
                        message=f"Only RETIRED versions can be reactivated (current status: {row['status']}).",
                    )
                if not bool(row["validation_passed"]) or int(row["chunk_count"]) == 0:
                    raise AppError(
                        status_code=422,
                        code="VALIDATION_NOT_PASSED",
                        message="Version cannot be reactivated without passing validation and having indexed chunks.",
                    )
                if bool(row["needs_review"]) and not acknowledge_low_confidence:
                    raise AppError(
                        status_code=422,
                        code="LOW_CONFIDENCE_REVIEW_REQUIRED",
                        message=(
                            "This version contains low-confidence OCR pages. "
                            "Set acknowledge_low_confidence=true after reviewing."
                        ),
                    )

                clean_reason = reason[:240]
                await tx.run(
                    """
                    MATCH (v:DocumentVersion {version_id: $version_id})
                    SET v.status = 'ACTIVE',
                        v.approved_by = $admin,
                        v.approved_at = $now,
                        v.reactivated_by = $admin,
                        v.reactivated_at = $now,
                        v.reactivation_reason = $reason
                    """,
                    version_id=version_id,
                    admin=admin_username,
                    now=now_iso,
                    reason=clean_reason,
                )
                await tx.commit()

                record = dict(row)
                record["reactivated_by"] = admin_username
                record["reactivated_at"] = now_iso
                record["reactivation_reason"] = clean_reason
                return _row_to_version_record(
                    record,
                    status_override="ACTIVE",
                    approved_by_override=admin_username,
                    approved_at_override=now_iso,
                )

    try:
        return await retry_with_backoff(
            lambda: asyncio.wait_for(_reactivate(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AppError:
        raise
    except AuthError as exc:
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database authentication failed.") from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable during reactivate: %s", type(exc).__name__)
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database is currently unavailable.") from exc
    finally:
        await driver.close()


async def delete_document_version(
    *,
    settings: Settings,
    version_id: str,
) -> int | None:
    """Permanently delete a non-ACTIVE version, its chunks, and version-scoped graph data.

    Returns the number of deleted TextChunk nodes, or None if the version was not in Neo4j.
    """
    driver = _open_driver(settings)

    async def _delete() -> int | None:
        async with driver.session(database=settings.neo4j_database) as session:
            async with await session.begin_transaction() as tx:
                res = await tx.run(
                    """
                    MATCH (v:DocumentVersion {version_id: $version_id})
                    OPTIONAL MATCH (d:SourceDocument)-[:HAS_VERSION]->(v)
                    RETURN v.status AS status, d.doc_id AS doc_id
                    """,
                    version_id=version_id,
                )
                row = await res.single()
                if row is None:
                    await tx.commit()
                    return None

                if row["status"] == "ACTIVE":
                    raise AppError(
                        status_code=409,
                        code="VERSION_ACTIVE_DELETE_BLOCKED",
                        message="Retire this version before deleting it.",
                    )

                doc_id = row["doc_id"]

                # Clean version-scoped graph edges and domain entities first.
                await tx.run(
                    """
                    MATCH ()-[r:APPLIES_TO|HAS_DEADLINE|REQUIRES|AFFECTS|SUPPORTED_BY]->()
                    WHERE r.version_id = $version_id
                    DELETE r
                    """,
                    version_id=version_id,
                )
                await tx.run(
                    """
                    MATCH (n)
                    WHERE (n:Rule OR n:AttendanceRequirement OR n:Fee OR n:Deadline)
                      AND n.version_id = $version_id
                    DETACH DELETE n
                    """,
                    version_id=version_id,
                )

                # Delete all chunks owned by this version and count them.
                chunk_res = await tx.run(
                    """
                    MATCH (v:DocumentVersion {version_id: $version_id})-[:CONTAINS]->(c:TextChunk)
                    WITH collect(c) AS chunks
                    FOREACH (ch IN chunks | DETACH DELETE ch)
                    RETURN size(chunks) AS deleted_chunks
                    """,
                    version_id=version_id,
                )
                chunk_row = await chunk_res.single()
                deleted_chunks = int(chunk_row["deleted_chunks"]) if chunk_row else 0

                # Remove the DocumentVersion node itself.
                await tx.run(
                    """
                    MATCH (v:DocumentVersion {version_id: $version_id})
                    DETACH DELETE v
                    """,
                    version_id=version_id,
                )

                # Remove the parent SourceDocument only when no versions remain.
                if doc_id:
                    await tx.run(
                        """
                        MATCH (d:SourceDocument {doc_id: $doc_id})
                        WHERE NOT (d)-[:HAS_VERSION]->(:DocumentVersion)
                        DETACH DELETE d
                        """,
                        doc_id=doc_id,
                    )

                await tx.commit()
                return deleted_chunks

    try:
        return await retry_with_backoff(
            lambda: asyncio.wait_for(_delete(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AppError:
        raise
    except AuthError as exc:
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database authentication failed.") from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable during delete: %s", type(exc).__name__)
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database is currently unavailable.") from exc
    finally:
        await driver.close()


async def update_version_metadata_in_neo4j(
    *,
    settings: Settings,
    version_id: str,
    document_name: str | None = None,
    category: str | None = None,
    effective_date: str | None = None,
    academic_year: str | None = None,
    applicable_programs: list[str] | None = None,
) -> DocumentVersionRecord:
    """Update document title, category, effective date, academic year, or applicable programs."""
    driver = _open_driver(settings)

    async def _update() -> DocumentVersionRecord:
        async with driver.session(database=settings.neo4j_database) as session:
            res = await session.run(
                """
                MATCH (d:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion {version_id: $version_id})
                SET d.title = coalesce($document_name, d.title),
                    v.category = coalesce($category, v.category),
                    d.category = coalesce($category, d.category),
                    v.effective_date = coalesce($effective_date, v.effective_date),
                    v.academic_year = coalesce($academic_year, v.academic_year),
                    v.applicable_programs = coalesce($applicable_programs, v.applicable_programs)
                WITH d, v
                OPTIONAL MATCH (v)-[:CONTAINS]->(c:TextChunk)
                RETURN d.doc_id AS doc_id,
                       d.title AS document_name,
                       v.version_id AS version_id,
                       v.version_label AS version_label,
                       coalesce(v.category, d.category, 'general') AS category,
                       v.status AS status,
                       coalesce(v.effective_date, '') AS effective_date,
                       coalesce(v.academic_year, 'ALL') AS academic_year,
                       coalesce(v.applicable_programs, ['ALL']) AS applicable_programs,
                       coalesce(v.page_count, 0) AS page_count,
                       count(c) AS chunk_count,
                       coalesce(v.needs_review, false) AS needs_review,
                       coalesce(v.uploaded_by, '') AS uploaded_by,
                       coalesce(v.uploaded_at, '') AS uploaded_at,
                       coalesce(v.graph_entities_count, 0) AS graph_entities_count,
                       coalesce(v.graph_relations_count, 0) AS graph_relations_count,
                       coalesce(v.graph_warnings, 0) AS graph_warnings,
                       coalesce(v.graph_warning_messages, []) AS graph_warning_messages,
                       v.approved_by AS approved_by,
                       v.approved_at AS approved_at,
                       v.superseded_by AS superseded_by,
                       v.retired_by AS retired_by,
                       v.retired_at AS retired_at,
                       v.retirement_reason AS retirement_reason,
                       v.reactivated_by AS reactivated_by,
                       v.reactivated_at AS reactivated_at,
                       v.reactivation_reason AS reactivation_reason
                """,
                version_id=version_id,
                document_name=document_name,
                category=category,
                effective_date=effective_date,
                academic_year=academic_year,
                applicable_programs=applicable_programs,
            )
            row = await res.single()
            if row is None:
                raise AppError(404, "VERSION_NOT_FOUND", "Document version not found.")
            return _row_to_version_record(dict(row))

    try:
        return await retry_with_backoff(
            lambda: asyncio.wait_for(_update(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AppError:
        raise
    except AuthError as exc:
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database authentication failed.") from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable during metadata update: %s", type(exc).__name__)
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database is currently unavailable.") from exc
    finally:
        await driver.close()


async def list_document_versions(
    *,
    settings: Settings,
    limit: int = 20,
    offset: int = 0,
    status_filter: str | None = None,
) -> tuple[int, list[DocumentVersionRecord]]:
    """Return paginated document versions stored in Neo4j."""
    driver = _open_driver(settings)

    async def _list() -> tuple[int, list[DocumentVersionRecord]]:
        async with driver.session(database=settings.neo4j_database) as session:
            cnt_res = await session.run(
                """
                MATCH (:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion)
                WHERE $status_filter IS NULL OR v.status = $status_filter
                RETURN count(v) AS total
                """,
                status_filter=status_filter,
            )
            total = int((await cnt_res.single())["total"])

            rows_res = await session.run(
                """
                MATCH (d:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion)
                WHERE $status_filter IS NULL OR v.status = $status_filter
                OPTIONAL MATCH (v)-[:CONTAINS]->(c:TextChunk)
                RETURN d.doc_id AS doc_id,
                       d.title AS document_name,
                       v.version_id AS version_id,
                       v.version_label AS version_label,
                       coalesce(v.category, d.category, 'general') AS category,
                       v.status AS status,
                       coalesce(v.effective_date, '') AS effective_date,
                       coalesce(v.academic_year, 'ALL') AS academic_year,
                       coalesce(v.applicable_programs, ['ALL']) AS applicable_programs,
                       coalesce(v.page_count, 0) AS page_count,
                       count(c) AS chunk_count,
                       coalesce(v.needs_review, false) AS needs_review,
                       coalesce(v.uploaded_by, '') AS uploaded_by,
                       coalesce(v.uploaded_at, '') AS uploaded_at,
                       coalesce(v.graph_entities_count, 0) AS graph_entities_count,
                       coalesce(v.graph_relations_count, 0) AS graph_relations_count,
                       coalesce(v.graph_warnings, 0) AS graph_warnings,
                       coalesce(v.graph_warning_messages, []) AS graph_warning_messages,
                       v.approved_by AS approved_by,
                       v.approved_at AS approved_at,
                       v.superseded_by AS superseded_by,
                       v.retired_by AS retired_by,
                       v.retired_at AS retired_at,
                       v.retirement_reason AS retirement_reason,
                       v.reactivated_by AS reactivated_by,
                       v.reactivated_at AS reactivated_at,
                       v.reactivation_reason AS reactivation_reason
                ORDER BY uploaded_at DESC
                SKIP $offset
                LIMIT $limit
                """,
                status_filter=status_filter,
                offset=offset,
                limit=limit,
            )
            items = [_row_to_version_record(dict(r)) async for r in rows_res]
            return total, items

    try:
        return await retry_with_backoff(
            lambda: asyncio.wait_for(_list(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AuthError as exc:
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database authentication failed.") from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable during version listing: %s", type(exc).__name__)
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database is currently unavailable.") from exc
    finally:
        await driver.close()


async def get_document_version(
    *,
    settings: Settings,
    version_id: str,
) -> DocumentVersionRecord:
    """Return full governance and graph extraction metrics for one DocumentVersion."""
    driver = _open_driver(settings)

    async def _get() -> DocumentVersionRecord:
        async with driver.session(database=settings.neo4j_database) as session:
            res = await session.run(
                """
                MATCH (d:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion {version_id: $version_id})
                OPTIONAL MATCH (v)-[:CONTAINS]->(c:TextChunk)
                RETURN d.doc_id AS doc_id,
                       d.title AS document_name,
                       v.version_id AS version_id,
                       v.version_label AS version_label,
                       coalesce(v.category, d.category, 'general') AS category,
                       v.status AS status,
                       coalesce(v.effective_date, '') AS effective_date,
                       coalesce(v.academic_year, 'ALL') AS academic_year,
                       coalesce(v.applicable_programs, ['ALL']) AS applicable_programs,
                       coalesce(v.page_count, 0) AS page_count,
                       count(c) AS chunk_count,
                       coalesce(v.needs_review, false) AS needs_review,
                       coalesce(v.uploaded_by, '') AS uploaded_by,
                       coalesce(v.uploaded_at, '') AS uploaded_at,
                       coalesce(v.graph_entities_count, 0) AS graph_entities_count,
                       coalesce(v.graph_relations_count, 0) AS graph_relations_count,
                       coalesce(v.graph_warnings, 0) AS graph_warnings,
                       coalesce(v.graph_warning_messages, []) AS graph_warning_messages,
                       v.approved_by AS approved_by,
                       v.approved_at AS approved_at,
                       v.superseded_by AS superseded_by,
                       v.retired_by AS retired_by,
                       v.retired_at AS retired_at,
                       v.retirement_reason AS retirement_reason,
                       v.reactivated_by AS reactivated_by,
                       v.reactivated_at AS reactivated_at,
                       v.reactivation_reason AS reactivation_reason
                """,
                version_id=version_id,
            )
            row = await res.single()
            if row is None:
                raise AppError(404, "VERSION_NOT_FOUND", "Document version not found.")
            return _row_to_version_record(dict(row))

    try:
        return await retry_with_backoff(
            lambda: asyncio.wait_for(_get(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AppError:
        raise
    except AuthError as exc:
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database authentication failed.") from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable fetching version detail: %s", type(exc).__name__)
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database is currently unavailable.") from exc
    finally:
        await driver.close()


async def hybrid_search_active_chunks(
    *,
    settings: Settings,
    question: str,
    query_embedding: list[float],
    top_k: int,
    as_of_date: str | None = None,
    academic_year: str | None = None,
    program: str | None = None,
) -> list[RetrievedChunk]:
    """Run vector + full-text search filtered strictly to ACTIVE, effective, and applicable versions."""
    driver = _open_driver(settings)
    # Over-fetch candidates so post-index ACTIVE/date/year filters never starve active results.
    candidate_k = max(top_k * 8, 40)
    lucene_query = build_safe_lucene_query(question)
    effective_cutoff = as_of_date or date.today().isoformat()

    async def _search() -> tuple[list[dict], list[dict]]:
        async with driver.session(database=settings.neo4j_database) as session:
            vec_res = await session.run(
                """
                CALL db.index.vector.queryNodes('chunk_embeddings', $candidate_k, $query_embedding)
                YIELD node AS c, score
                MATCH (d:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion)-[:CONTAINS]->(c)
                WHERE v.status = 'ACTIVE'
                  AND (v.effective_date IS NULL OR v.effective_date = '' OR v.effective_date <= $as_of_date)
                  AND ($academic_year IS NULL OR v.academic_year IS NULL OR v.academic_year = 'ALL' OR v.academic_year = $academic_year)
                  AND ($program IS NULL OR v.applicable_programs IS NULL OR ANY(p IN v.applicable_programs WHERE toLower(p) IN ['all', toLower($program)]))
                RETURN c.chunk_id AS chunk_id,
                       c.text AS text,
                       c.page_number AS page_number,
                       c.chunk_index AS chunk_index,
                       d.doc_id AS doc_id,
                       d.title AS document_name,
                       v.version_id AS version_id,
                       v.version_label AS version_label,
                       coalesce(v.category, d.category, 'general') AS category,
                       coalesce(v.effective_date, '') AS effective_date,
                       coalesce(v.academic_year, 'ALL') AS academic_year,
                       coalesce(v.applicable_programs, ['ALL']) AS applicable_programs,
                       score AS score
                ORDER BY score DESC
                LIMIT $candidate_k
                """,
                candidate_k=candidate_k,
                query_embedding=query_embedding,
                as_of_date=effective_cutoff,
                academic_year=academic_year,
                program=program,
            )
            vector_rows = [dict(record) async for record in vec_res]

            keyword_rows: list[dict] = []
            if lucene_query:
                kw_res = await session.run(
                    """
                    CALL db.index.fulltext.queryNodes('chunk_text_fulltext', $lucene_query)
                    YIELD node AS c, score
                    MATCH (d:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion)-[:CONTAINS]->(c)
                    WHERE v.status = 'ACTIVE'
                      AND (v.effective_date IS NULL OR v.effective_date = '' OR v.effective_date <= $as_of_date)
                      AND ($academic_year IS NULL OR v.academic_year IS NULL OR v.academic_year = 'ALL' OR v.academic_year = $academic_year)
                      AND ($program IS NULL OR v.applicable_programs IS NULL OR ANY(p IN v.applicable_programs WHERE toLower(p) IN ['all', toLower($program)]))
                    RETURN c.chunk_id AS chunk_id,
                           c.text AS text,
                           c.page_number AS page_number,
                           c.chunk_index AS chunk_index,
                           d.doc_id AS doc_id,
                           d.title AS document_name,
                           v.version_id AS version_id,
                           v.version_label AS version_label,
                           coalesce(v.category, d.category, 'general') AS category,
                           coalesce(v.effective_date, '') AS effective_date,
                           coalesce(v.academic_year, 'ALL') AS academic_year,
                           coalesce(v.applicable_programs, ['ALL']) AS applicable_programs,
                           score AS score
                    ORDER BY score DESC
                    LIMIT $candidate_k
                    """,
                    lucene_query=lucene_query,
                    candidate_k=candidate_k,
                    as_of_date=effective_cutoff,
                    academic_year=academic_year,
                    program=program,
                )
                keyword_rows = [dict(record) async for record in kw_res]

            return vector_rows, keyword_rows

    try:
        vector_rows, keyword_rows = await retry_with_backoff(
            lambda: asyncio.wait_for(_search(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AuthError as exc:
        logger.warning("Neo4j authentication failed during search.")
        raise AppError(
            status_code=503,
            code="NEO4J_UNAVAILABLE",
            message="Neo4j database authentication failed.",
        ) from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable during search: %s", type(exc).__name__)
        raise AppError(
            status_code=503,
            code="NEO4J_UNAVAILABLE",
            message="Neo4j database is currently unavailable.",
        ) from exc
    finally:
        await driver.close()

    # Merge vector and keyword rankings via Reciprocal Rank Fusion (k=60).
    merged: dict[str, dict] = {}
    rrf_k = 60.0

    for rank, row in enumerate(vector_rows, start=1):
        cid = row["chunk_id"]
        entry = merged.setdefault(
            cid,
            {
                **row,
                "vector_score": 0.0,
                "keyword_score": 0.0,
                "rrf_score": 0.0,
            },
        )
        entry["vector_score"] = float(row["score"])
        entry["rrf_score"] += 1.0 / (rrf_k + rank)

    for rank, row in enumerate(keyword_rows, start=1):
        cid = row["chunk_id"]
        entry = merged.setdefault(
            cid,
            {
                **row,
                "vector_score": 0.0,
                "keyword_score": 0.0,
                "rrf_score": 0.0,
            },
        )
        entry["keyword_score"] = float(row["score"])
        entry["rrf_score"] += 1.0 / (rrf_k + rank)

    ranked = sorted(merged.values(), key=lambda item: item["rrf_score"], reverse=True)[:top_k]
    return [
        RetrievedChunk(
            chunk_id=str(item["chunk_id"]),
            doc_id=str(item["doc_id"]),
            document_name=str(item["document_name"]),
            version_id=str(item["version_id"]),
            version_label=str(item["version_label"]),
            page_number=int(item["page_number"]),
            chunk_index=int(item["chunk_index"]),
            text=str(item["text"]),
            vector_score=round(float(item["vector_score"]), 4),
            keyword_score=round(float(item["keyword_score"]), 4),
            rrf_score=round(float(item["rrf_score"]), 6),
            category=str(item.get("category") or "general"),
            effective_date=str(item.get("effective_date") or ""),
            academic_year=str(item.get("academic_year") or "ALL"),
            applicable_programs=tuple(item.get("applicable_programs") or ["ALL"]),
        )
        for item in ranked
    ]
