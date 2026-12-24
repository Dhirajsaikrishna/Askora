"""Parameterized Neo4j graph persistence and admin provenance review queries.

Cypher does not allow parameterizing node labels or relationship types, so
this module maps allowlisted labels and relationship types to static Cypher
templates (never interpolating user or LLM text).
"""

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timezone
import logging
import random
from typing import Literal

from neo4j import AsyncGraphDatabase, AsyncSession
from neo4j.exceptions import AuthError, Neo4jError, ServiceUnavailable
from pydantic import BaseModel, Field

from app.core.config import Settings
from app.core.errors import AppError
from app.services.graph_extract import DocumentGraphPayload
from app.services.health import retry_with_backoff

logger = logging.getLogger(__name__)

_ENTITY_MERGE_CYPHER: dict[str, str] = {
    "Rule": """
        UNWIND $items AS item
        MERGE (n:Rule {entity_id: item.entity_id})
        SET n.canonical_key = item.canonical_key,
            n.name = item.name,
            n.summary = item.summary,
            n.key_value = item.key_value,
            n.doc_id = item.doc_id,
            n.version_id = item.version_id,
            n.extraction_type = item.extraction_type,
            n.review_status = item.review_status,
            n.source_chunk_ids = item.source_chunk_ids,
            n.page_numbers = item.page_numbers
        WITH n, item
        UNWIND item.supported_by AS ref
        MATCH (c:TextChunk {chunk_id: ref.chunk_id})
        MERGE (n)-[s:SUPPORTED_BY]->(c)
        SET s.chunk_id = ref.chunk_id,
            s.page_number = ref.page_number,
            s.evidence_quote = ref.evidence_quote,
            s.version_id = item.version_id,
            s.extraction_type = item.extraction_type,
            s.review_status = item.review_status
    """,
    "AttendanceRequirement": """
        UNWIND $items AS item
        MERGE (n:AttendanceRequirement {entity_id: item.entity_id})
        SET n.canonical_key = item.canonical_key,
            n.name = item.name,
            n.summary = item.summary,
            n.key_value = item.key_value,
            n.doc_id = item.doc_id,
            n.version_id = item.version_id,
            n.extraction_type = item.extraction_type,
            n.review_status = item.review_status,
            n.source_chunk_ids = item.source_chunk_ids,
            n.page_numbers = item.page_numbers
        WITH n, item
        UNWIND item.supported_by AS ref
        MATCH (c:TextChunk {chunk_id: ref.chunk_id})
        MERGE (n)-[s:SUPPORTED_BY]->(c)
        SET s.chunk_id = ref.chunk_id,
            s.page_number = ref.page_number,
            s.evidence_quote = ref.evidence_quote,
            s.version_id = item.version_id,
            s.extraction_type = item.extraction_type,
            s.review_status = item.review_status
    """,
    "Fee": """
        UNWIND $items AS item
        MERGE (n:Fee {entity_id: item.entity_id})
        SET n.canonical_key = item.canonical_key,
            n.name = item.name,
            n.summary = item.summary,
            n.key_value = item.key_value,
            n.doc_id = item.doc_id,
            n.version_id = item.version_id,
            n.extraction_type = item.extraction_type,
            n.review_status = item.review_status,
            n.source_chunk_ids = item.source_chunk_ids,
            n.page_numbers = item.page_numbers
        WITH n, item
        UNWIND item.supported_by AS ref
        MATCH (c:TextChunk {chunk_id: ref.chunk_id})
        MERGE (n)-[s:SUPPORTED_BY]->(c)
        SET s.chunk_id = ref.chunk_id,
            s.page_number = ref.page_number,
            s.evidence_quote = ref.evidence_quote,
            s.version_id = item.version_id,
            s.extraction_type = item.extraction_type,
            s.review_status = item.review_status
    """,
    "Deadline": """
        UNWIND $items AS item
        MERGE (n:Deadline {entity_id: item.entity_id})
        SET n.canonical_key = item.canonical_key,
            n.name = item.name,
            n.summary = item.summary,
            n.key_value = item.key_value,
            n.doc_id = item.doc_id,
            n.version_id = item.version_id,
            n.extraction_type = item.extraction_type,
            n.review_status = item.review_status,
            n.source_chunk_ids = item.source_chunk_ids,
            n.page_numbers = item.page_numbers
        WITH n, item
        UNWIND item.supported_by AS ref
        MATCH (c:TextChunk {chunk_id: ref.chunk_id})
        MERGE (n)-[s:SUPPORTED_BY]->(c)
        SET s.chunk_id = ref.chunk_id,
            s.page_number = ref.page_number,
            s.evidence_quote = ref.evidence_quote,
            s.version_id = item.version_id,
            s.extraction_type = item.extraction_type,
            s.review_status = item.review_status
    """,
    "Program": """
        UNWIND $items AS item
        MERGE (n:Program {entity_id: item.entity_id})
        ON CREATE SET
            n.canonical_key = item.canonical_key,
            n.name = item.name,
            n.summary = item.summary,
            n.extraction_type = item.extraction_type,
            n.review_status = item.review_status
        WITH n, item
        UNWIND item.supported_by AS ref
        MATCH (c:TextChunk {chunk_id: ref.chunk_id})
        MERGE (n)-[s:SUPPORTED_BY]->(c)
        SET s.chunk_id = ref.chunk_id,
            s.page_number = ref.page_number,
            s.evidence_quote = ref.evidence_quote,
            s.version_id = item.version_id,
            s.extraction_type = item.extraction_type,
            s.review_status = item.review_status
    """,
}

_REL_MERGE_CYPHER: dict[str, str] = {
    "APPLIES_TO": """
        UNWIND $items AS item
        MATCH (src {entity_id: item.source_entity_id})
        MATCH (tgt {entity_id: item.target_entity_id})
        MERGE (src)-[r:APPLIES_TO {rel_id: item.rel_id}]->(tgt)
        SET r.doc_id = item.doc_id,
            r.version_id = item.version_id,
            r.source_chunk_id = item.source_chunk_id,
            r.page_number = item.page_number,
            r.evidence_quote = item.evidence_quote,
            r.extraction_type = item.extraction_type,
            r.review_status = item.review_status
    """,
    "HAS_DEADLINE": """
        UNWIND $items AS item
        MATCH (src {entity_id: item.source_entity_id})
        MATCH (tgt {entity_id: item.target_entity_id})
        MERGE (src)-[r:HAS_DEADLINE {rel_id: item.rel_id}]->(tgt)
        SET r.doc_id = item.doc_id,
            r.version_id = item.version_id,
            r.source_chunk_id = item.source_chunk_id,
            r.page_number = item.page_number,
            r.evidence_quote = item.evidence_quote,
            r.extraction_type = item.extraction_type,
            r.review_status = item.review_status
    """,
    "REQUIRES": """
        UNWIND $items AS item
        MATCH (src {entity_id: item.source_entity_id})
        MATCH (tgt {entity_id: item.target_entity_id})
        MERGE (src)-[r:REQUIRES {rel_id: item.rel_id}]->(tgt)
        SET r.doc_id = item.doc_id,
            r.version_id = item.version_id,
            r.source_chunk_id = item.source_chunk_id,
            r.page_number = item.page_number,
            r.evidence_quote = item.evidence_quote,
            r.extraction_type = item.extraction_type,
            r.review_status = item.review_status
    """,
    "AFFECTS": """
        UNWIND $items AS item
        MATCH (src {entity_id: item.source_entity_id})
        MATCH (tgt {entity_id: item.target_entity_id})
        MERGE (src)-[r:AFFECTS {rel_id: item.rel_id}]->(tgt)
        SET r.doc_id = item.doc_id,
            r.version_id = item.version_id,
            r.source_chunk_id = item.source_chunk_id,
            r.page_number = item.page_number,
            r.evidence_quote = item.evidence_quote,
            r.extraction_type = item.extraction_type,
            r.review_status = item.review_status
    """,
}


class PendingGraphRelationItem(BaseModel):
    """Admin review record showing both endpoint names and the exact evidence quote."""

    rel_id: str
    relation_type: str
    source_entity_id: str
    source_name: str
    source_label: str
    target_entity_id: str
    target_name: str
    target_label: str
    version_id: str
    document_name: str
    source_chunk_id: str
    page_number: int
    evidence_quote: str
    extraction_type: str
    review_status: str


class GraphEntityView(BaseModel):
    """Entity view returned by the version graph inspection endpoint."""

    entity_id: str
    entity_type: str
    name: str
    summary: str
    key_value: str
    source_chunk_ids: list[str] = Field(default_factory=list)
    page_numbers: list[int] = Field(default_factory=list)
    extraction_type: str
    review_status: str


class VersionGraphResponse(BaseModel):
    """Complete extracted knowledge graph summary for one DocumentVersion."""

    version_id: str
    entities: list[GraphEntityView] = Field(default_factory=list)
    relations: list[PendingGraphRelationItem] = Field(default_factory=list)


@dataclass(frozen=True)
class GraphExpansionChunk:
    """Active chunk discovered by traversing approved graph edges from seed chunks."""

    chunk_id: str
    doc_id: str
    document_name: str
    version_id: str
    version_label: str
    page_number: int
    chunk_index: int
    text: str
    category: str = "general"
    effective_date: str = ""
    academic_year: str = "ALL"
    applicable_programs: tuple[str, ...] = ("ALL",)
    hops: int = 1


@dataclass(frozen=True)
class GraphExpansionResult:
    """Extra active chunks plus human-readable approved graph links."""

    extra_chunks: list[GraphExpansionChunk]
    graph_facts: list[str]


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


async def write_version_graph_in_session(
    session: AsyncSession,
    *,
    version_id: str,
    graph_payload: DocumentGraphPayload,
) -> None:
    """Idempotently replace and MERGE domain entities, SUPPORTED_BY links, and relations."""
    # Clean previous version-scoped graph edges and entities before writing fresh MERGEs.
    await session.run(
        """
        MATCH ()-[r:APPLIES_TO|HAS_DEADLINE|REQUIRES|AFFECTS|SUPPORTED_BY]->()
        WHERE r.version_id = $version_id
        DELETE r
        """,
        version_id=version_id,
    )
    await session.run(
        """
        MATCH (n)
        WHERE (n:Rule OR n:AttendanceRequirement OR n:Fee OR n:Deadline)
          AND n.version_id = $version_id
        DETACH DELETE n
        """,
        version_id=version_id,
    )

    # Group entities by allowlisted label and write using static Cypher templates.
    entities_by_label: dict[str, list[dict]] = {}
    for ent in graph_payload.entities:
        if ent.entity_type not in _ENTITY_MERGE_CYPHER:
            continue
        entities_by_label.setdefault(ent.entity_type, []).append(
            {
                "entity_id": ent.entity_id,
                "canonical_key": ent.canonical_key,
                "name": ent.name,
                "summary": ent.summary,
                "key_value": ent.key_value,
                "doc_id": ent.doc_id,
                "version_id": ent.version_id,
                "extraction_type": ent.extraction_type,
                "review_status": ent.review_status,
                "source_chunk_ids": [ref.chunk_id for ref in ent.supported_by],
                "page_numbers": sorted({ref.page_number for ref in ent.supported_by}),
                "supported_by": [
                    {
                        "chunk_id": ref.chunk_id,
                        "page_number": ref.page_number,
                        "evidence_quote": ref.evidence_quote,
                    }
                    for ref in ent.supported_by
                ],
            }
        )

    for label, items in entities_by_label.items():
        await session.run(_ENTITY_MERGE_CYPHER[label], items=items)

    # Group relationships by allowlisted type and write using static Cypher templates.
    rels_by_type: dict[str, list[dict]] = {}
    for rel in graph_payload.relations:
        if rel.relation_type not in _REL_MERGE_CYPHER:
            continue
        rels_by_type.setdefault(rel.relation_type, []).append(
            {
                "rel_id": rel.rel_id,
                "source_entity_id": rel.source_entity_id,
                "target_entity_id": rel.target_entity_id,
                "doc_id": rel.doc_id,
                "version_id": rel.version_id,
                "source_chunk_id": rel.source_chunk_id,
                "page_number": rel.page_number,
                "evidence_quote": rel.evidence_quote,
                "extraction_type": rel.extraction_type,
                "review_status": rel.review_status,
            }
        )

    for rel_type, items in rels_by_type.items():
        await session.run(_REL_MERGE_CYPHER[rel_type], items=items)


async def list_pending_graph_relationships(
    *,
    settings: Settings,
    limit: int = 20,
    offset: int = 0,
) -> tuple[int, list[PendingGraphRelationItem]]:
    """Return paginated inferred/pending_review relationships with endpoint names and quotes."""
    driver = _open_driver(settings)

    async def _fetch() -> tuple[int, list[PendingGraphRelationItem]]:
        async with driver.session(database=settings.neo4j_database) as session:
            cnt_res = await session.run(
                """
                MATCH ()-[r:APPLIES_TO|HAS_DEADLINE|REQUIRES|AFFECTS]->()
                WHERE r.review_status = 'pending_review'
                RETURN count(r) AS total
                """
            )
            total = int((await cnt_res.single())["total"])

            rows_res = await session.run(
                """
                MATCH (src)-[r:APPLIES_TO|HAS_DEADLINE|REQUIRES|AFFECTS]->(tgt)
                WHERE r.review_status = 'pending_review'
                OPTIONAL MATCH (d:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion {version_id: r.version_id})
                RETURN r.rel_id AS rel_id,
                       type(r) AS relation_type,
                       src.entity_id AS source_entity_id,
                       coalesce(src.name, src.entity_id) AS source_name,
                       head(labels(src)) AS source_label,
                       tgt.entity_id AS target_entity_id,
                       coalesce(tgt.name, tgt.entity_id) AS target_name,
                       head(labels(tgt)) AS target_label,
                       r.version_id AS version_id,
                       coalesce(d.title, '') AS document_name,
                       coalesce(r.source_chunk_id, '') AS source_chunk_id,
                       coalesce(r.page_number, 0) AS page_number,
                       coalesce(r.evidence_quote, '') AS evidence_quote,
                       coalesce(r.extraction_type, 'inferred') AS extraction_type,
                       coalesce(r.review_status, 'pending_review') AS review_status
                ORDER BY r.page_number ASC, r.rel_id ASC
                SKIP $offset
                LIMIT $limit
                """,
                offset=offset,
                limit=limit,
            )
            items = [
                PendingGraphRelationItem(**dict(row))
                async for row in rows_res
            ]
            return total, items

    try:
        return await retry_with_backoff(
            lambda: asyncio.wait_for(_fetch(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AuthError as exc:
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database authentication failed.") from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable listing pending graph edges: %s", type(exc).__name__)
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database is currently unavailable.") from exc
    finally:
        await driver.close()


async def review_graph_relationship(
    *,
    settings: Settings,
    rel_id: str,
    decision: Literal["approved", "rejected"],
    admin_username: str,
) -> PendingGraphRelationItem:
    """Approve or reject a pending inferred relationship in Neo4j."""
    driver = _open_driver(settings)
    now_iso = datetime.now(timezone.utc).isoformat()

    async def _review() -> PendingGraphRelationItem:
        async with driver.session(database=settings.neo4j_database) as session:
            res = await session.run(
                """
                MATCH (src)-[r:APPLIES_TO|HAS_DEADLINE|REQUIRES|AFFECTS {rel_id: $rel_id}]->(tgt)
                SET r.review_status = $decision,
                    r.reviewed_by = $admin,
                    r.reviewed_at = $now
                WITH src, r, tgt
                OPTIONAL MATCH (d:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion {version_id: r.version_id})
                RETURN r.rel_id AS rel_id,
                       type(r) AS relation_type,
                       src.entity_id AS source_entity_id,
                       coalesce(src.name, src.entity_id) AS source_name,
                       head(labels(src)) AS source_label,
                       tgt.entity_id AS target_entity_id,
                       coalesce(tgt.name, tgt.entity_id) AS target_name,
                       head(labels(tgt)) AS target_label,
                       r.version_id AS version_id,
                       coalesce(d.title, '') AS document_name,
                       coalesce(r.source_chunk_id, '') AS source_chunk_id,
                       coalesce(r.page_number, 0) AS page_number,
                       coalesce(r.evidence_quote, '') AS evidence_quote,
                       coalesce(r.extraction_type, 'inferred') AS extraction_type,
                       r.review_status AS review_status
                """,
                rel_id=rel_id,
                decision=decision,
                admin=admin_username,
                now=now_iso,
            )
            row = await res.single()
            if row is None:
                raise AppError(
                    status_code=404,
                    code="RELATIONSHIP_NOT_FOUND",
                    message="Graph relationship not found.",
                )
            return PendingGraphRelationItem(**dict(row))

    try:
        return await retry_with_backoff(
            lambda: asyncio.wait_for(_review(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AppError:
        raise
    except AuthError as exc:
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database authentication failed.") from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable reviewing graph edge: %s", type(exc).__name__)
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database is currently unavailable.") from exc
    finally:
        await driver.close()


async def get_version_graph_summary(
    *,
    settings: Settings,
    version_id: str,
) -> VersionGraphResponse:
    """Return all domain entities and relationships extracted for one DocumentVersion."""
    driver = _open_driver(settings)

    async def _fetch() -> VersionGraphResponse:
        async with driver.session(database=settings.neo4j_database) as session:
            ver_check = await session.run(
                "MATCH (v:DocumentVersion {version_id: $version_id}) RETURN v.version_id AS vid",
                version_id=version_id,
            )
            if (await ver_check.single()) is None:
                raise AppError(
                    status_code=404,
                    code="VERSION_NOT_FOUND",
                    message="Document version not found.",
                )

            ent_res = await session.run(
                """
                MATCH (n)-[:SUPPORTED_BY]->(c:TextChunk)<-[:CONTAINS]-(:DocumentVersion {version_id: $version_id})
                WHERE n:Rule OR n:AttendanceRequirement OR n:Fee OR n:Deadline OR n:Program
                WITH DISTINCT n
                RETURN n.entity_id AS entity_id,
                       head(labels(n)) AS entity_type,
                       coalesce(n.name, '') AS name,
                       coalesce(n.summary, '') AS summary,
                       coalesce(n.key_value, '') AS key_value,
                       coalesce(n.source_chunk_ids, []) AS source_chunk_ids,
                       coalesce(n.page_numbers, []) AS page_numbers,
                       coalesce(n.extraction_type, 'extracted') AS extraction_type,
                       coalesce(n.review_status, 'approved') AS review_status
                ORDER BY entity_type ASC, name ASC
                """,
                version_id=version_id,
            )
            entities = [GraphEntityView(**dict(row)) async for row in ent_res]

            rel_res = await session.run(
                """
                MATCH (src)-[r:APPLIES_TO|HAS_DEADLINE|REQUIRES|AFFECTS]->(tgt)
                WHERE r.version_id = $version_id
                OPTIONAL MATCH (d:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion {version_id: r.version_id})
                RETURN r.rel_id AS rel_id,
                       type(r) AS relation_type,
                       src.entity_id AS source_entity_id,
                       coalesce(src.name, src.entity_id) AS source_name,
                       head(labels(src)) AS source_label,
                       tgt.entity_id AS target_entity_id,
                       coalesce(tgt.name, tgt.entity_id) AS target_name,
                       head(labels(tgt)) AS target_label,
                       r.version_id AS version_id,
                       coalesce(d.title, '') AS document_name,
                       coalesce(r.source_chunk_id, '') AS source_chunk_id,
                       coalesce(r.page_number, 0) AS page_number,
                       coalesce(r.evidence_quote, '') AS evidence_quote,
                       coalesce(r.extraction_type, 'extracted') AS extraction_type,
                       coalesce(r.review_status, 'approved') AS review_status
                ORDER BY page_number ASC, rel_id ASC
                """,
                version_id=version_id,
            )
            relations = [PendingGraphRelationItem(**dict(row)) async for row in rel_res]
            return VersionGraphResponse(
                version_id=version_id,
                entities=entities,
                relations=relations,
            )

    try:
        return await retry_with_backoff(
            lambda: asyncio.wait_for(_fetch(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AppError:
        raise
    except AuthError as exc:
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database authentication failed.") from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable fetching version graph: %s", type(exc).__name__)
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database is currently unavailable.") from exc
    finally:
        await driver.close()


# Static allowlisted traversal templates prevent Cypher injection and hub explosion via Program nodes.
_GRAPH_EXPAND_CYPHER: dict[int, str] = {
    1: """
        UNWIND $seed_chunk_ids AS seed_cid
        MATCH (seed_chunk:TextChunk {chunk_id: seed_cid})<-[:SUPPORTED_BY]-(seed_ent)
        WHERE seed_ent:Rule OR seed_ent:AttendanceRequirement OR seed_ent:Fee OR seed_ent:Deadline
        MATCH (seed_ent)-[rel:APPLIES_TO|HAS_DEADLINE|REQUIRES|AFFECTS]-(related)
        WHERE rel.review_status = 'approved'
          AND (related:Rule OR related:AttendanceRequirement OR related:Fee OR related:Deadline)
        MATCH (related)-[sb:SUPPORTED_BY]->(extra:TextChunk)<-[:CONTAINS]-(v:DocumentVersion)<-[:HAS_VERSION]-(d:SourceDocument)
        WHERE coalesce(sb.review_status, 'approved') = 'approved'
          AND v.status = 'ACTIVE'
          AND (v.effective_date IS NULL OR v.effective_date = '' OR v.effective_date <= $as_of_date)
          AND ($academic_year IS NULL OR v.academic_year IS NULL OR v.academic_year = 'ALL' OR v.academic_year = $academic_year)
          AND ($program IS NULL OR v.applicable_programs IS NULL OR ANY(p IN v.applicable_programs WHERE toLower(p) IN ['all', toLower($program)]))
          AND NOT extra.chunk_id IN $seed_chunk_ids
        WITH extra, v, d, seed_ent, rel, related, 1 AS hops
        ORDER BY hops ASC, v.effective_date DESC, extra.page_number ASC
        RETURN extra.chunk_id AS chunk_id,
               d.doc_id AS doc_id,
               d.title AS document_name,
               v.version_id AS version_id,
               v.version_label AS version_label,
               extra.page_number AS page_number,
               extra.chunk_index AS chunk_index,
               extra.text AS text,
               coalesce(v.category, d.category, 'general') AS category,
               coalesce(v.effective_date, '') AS effective_date,
               coalesce(v.academic_year, 'ALL') AS academic_year,
               coalesce(v.applicable_programs, ['ALL']) AS applicable_programs,
               hops AS hops,
               coalesce(seed_ent.name, seed_ent.entity_id) AS src_name,
               type(rel) AS rel_type,
               coalesce(related.name, related.entity_id) AS tgt_name,
               coalesce(rel.page_number, extra.page_number) AS rel_page,
               coalesce(rel.evidence_quote, '') AS rel_quote
        LIMIT $raw_limit
    """,
    2: """
        UNWIND $seed_chunk_ids AS seed_cid
        MATCH (seed_chunk:TextChunk {chunk_id: seed_cid})<-[:SUPPORTED_BY]-(seed_ent)
        WHERE seed_ent:Rule OR seed_ent:AttendanceRequirement OR seed_ent:Fee OR seed_ent:Deadline
        MATCH path = (seed_ent)-[rels:APPLIES_TO|HAS_DEADLINE|REQUIRES|AFFECTS*1..2]-(related)
        WHERE ALL(r IN rels WHERE r.review_status = 'approved')
          AND (size(nodes(path)) = 2 OR NOT nodes(path)[1]:Program)
          AND (related:Rule OR related:AttendanceRequirement OR related:Fee OR related:Deadline)
        MATCH (related)-[sb:SUPPORTED_BY]->(extra:TextChunk)<-[:CONTAINS]-(v:DocumentVersion)<-[:HAS_VERSION]-(d:SourceDocument)
        WHERE coalesce(sb.review_status, 'approved') = 'approved'
          AND v.status = 'ACTIVE'
          AND (v.effective_date IS NULL OR v.effective_date = '' OR v.effective_date <= $as_of_date)
          AND ($academic_year IS NULL OR v.academic_year IS NULL OR v.academic_year = 'ALL' OR v.academic_year = $academic_year)
          AND ($program IS NULL OR v.applicable_programs IS NULL OR ANY(p IN v.applicable_programs WHERE toLower(p) IN ['all', toLower($program)]))
          AND NOT extra.chunk_id IN $seed_chunk_ids
        WITH extra, v, d, seed_ent, rels[0] AS first_rel, related, length(path) AS hops
        ORDER BY hops ASC, v.effective_date DESC, extra.page_number ASC
        RETURN extra.chunk_id AS chunk_id,
               d.doc_id AS doc_id,
               d.title AS document_name,
               v.version_id AS version_id,
               v.version_label AS version_label,
               extra.page_number AS page_number,
               extra.chunk_index AS chunk_index,
               extra.text AS text,
               coalesce(v.category, d.category, 'general') AS category,
               coalesce(v.effective_date, '') AS effective_date,
               coalesce(v.academic_year, 'ALL') AS academic_year,
               coalesce(v.applicable_programs, ['ALL']) AS applicable_programs,
               hops AS hops,
               coalesce(seed_ent.name, seed_ent.entity_id) AS src_name,
               type(first_rel) AS rel_type,
               coalesce(related.name, related.entity_id) AS tgt_name,
               coalesce(first_rel.page_number, extra.page_number) AS rel_page,
               coalesce(first_rel.evidence_quote, '') AS rel_quote
        LIMIT $raw_limit
    """,
}


async def expand_active_graph_context(
    *,
    settings: Settings,
    seed_chunk_ids: list[str],
    as_of_date: str | None = None,
    academic_year: str | None = None,
    program: str | None = None,
    max_hops: int = 2,
    max_extra_chunks: int = 3,
) -> GraphExpansionResult:
    """Traverse approved graph relationships (1-2 hops) to retrieve linked ACTIVE chunks."""
    if not seed_chunk_ids or max_extra_chunks <= 0:
        return GraphExpansionResult(extra_chunks=[], graph_facts=[])

    hop_key = 1 if max_hops <= 1 else 2
    cypher = _GRAPH_EXPAND_CYPHER[hop_key]
    effective_cutoff = as_of_date or date.today().isoformat()
    raw_limit = max(max_extra_chunks * 5, 15)
    driver = _open_driver(settings)

    async def _expand() -> list[dict]:
        async with driver.session(database=settings.neo4j_database) as session:
            res = await session.run(
                cypher,
                seed_chunk_ids=seed_chunk_ids,
                as_of_date=effective_cutoff,
                academic_year=academic_year,
                program=program,
                raw_limit=raw_limit,
            )
            return [dict(r) async for r in res]

    try:
        rows = await retry_with_backoff(
            lambda: asyncio.wait_for(_expand(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AuthError as exc:
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database authentication failed.") from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable during graph expansion: %s", type(exc).__name__)
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database is currently unavailable.") from exc
    finally:
        await driver.close()

    chunks_by_id: dict[str, GraphExpansionChunk] = {}
    graph_facts: list[str] = []
    seen_facts: set[str] = set()

    for row in rows:
        cid = str(row["chunk_id"])
        if cid not in chunks_by_id:
            if len(chunks_by_id) >= max_extra_chunks:
                continue
            chunks_by_id[cid] = GraphExpansionChunk(
                chunk_id=cid,
                doc_id=str(row["doc_id"]),
                document_name=str(row["document_name"]),
                version_id=str(row["version_id"]),
                version_label=str(row["version_label"]),
                page_number=int(row["page_number"]),
                chunk_index=int(row["chunk_index"]),
                text=str(row["text"]),
                category=str(row.get("category") or "general"),
                effective_date=str(row.get("effective_date") or ""),
                academic_year=str(row.get("academic_year") or "ALL"),
                applicable_programs=tuple(row.get("applicable_programs") or ["ALL"]),
                hops=int(row.get("hops") or 1),
            )

        fact_text = (
            f"{row['src_name']} --[{row['rel_type']}]--> {row['tgt_name']} "
            f"({row['version_label']}, p.{row['rel_page']})"
        )
        if fact_text not in seen_facts and len(graph_facts) < 6:
            seen_facts.add(fact_text)
            graph_facts.append(fact_text)

    return GraphExpansionResult(
        extra_chunks=list(chunks_by_id.values()),
        graph_facts=graph_facts,
    )


async def get_global_graph_status_counts(settings: Settings) -> dict[str, int]:
    """Return approved vs pending_review relationship counts across Neo4j for comparison reports."""
    driver = _open_driver(settings)

    async def _counts() -> dict[str, int]:
        async with driver.session(database=settings.neo4j_database) as session:
            ent_res = await session.run(
                """
                MATCH (n)
                WHERE n:Rule OR n:AttendanceRequirement OR n:Fee OR n:Deadline OR n:Program
                RETURN count(n) AS entities_total
                """
            )
            entities_total = int((await ent_res.single())["entities_total"])

            rel_res = await session.run(
                """
                MATCH ()-[r:APPLIES_TO|HAS_DEADLINE|REQUIRES|AFFECTS]->()
                RETURN coalesce(r.extraction_type, 'extracted') AS extraction_type,
                       coalesce(r.review_status, 'approved') AS review_status,
                       count(r) AS cnt
                """
            )
            extracted_approved = 0
            inferred_approved = 0
            pending_review = 0
            rejected = 0
            async for row in rel_res:
                ext_type = str(row["extraction_type"])
                rev_status = str(row["review_status"])
                cnt = int(row["cnt"])
                if rev_status == "pending_review":
                    pending_review += cnt
                elif rev_status == "rejected":
                    rejected += cnt
                elif rev_status == "approved":
                    if ext_type == "extracted":
                        extracted_approved += cnt
                    else:
                        inferred_approved += cnt
            return {
                "entities_total": entities_total,
                "relations_extracted_approved": extracted_approved,
                "relations_inferred_approved": inferred_approved,
                "relations_approved_total": extracted_approved + inferred_approved,
                "relations_pending_review": pending_review,
                "relations_rejected": rejected,
            }

    try:
        return await retry_with_backoff(
            lambda: asyncio.wait_for(_counts(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AuthError as exc:
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database authentication failed.") from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable fetching graph counts: %s", type(exc).__name__)
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database is currently unavailable.") from exc
    finally:
        await driver.close()


async def sample_approved_graph_relationships(
    settings: Settings,
    *,
    limit: int = 20,
    seed: int = 42,
) -> list[PendingGraphRelationItem]:
    """Return a reproducible sample of approved graph edges for human accuracy grading."""
    if limit <= 0:
        return []

    driver = _open_driver(settings)
    pool_limit = max(limit * 5, 50)

    async def _fetch_pool() -> list[PendingGraphRelationItem]:
        async with driver.session(database=settings.neo4j_database) as session:
            res = await session.run(
                """
                MATCH (src)-[r:APPLIES_TO|HAS_DEADLINE|REQUIRES|AFFECTS]->(tgt)
                WHERE coalesce(r.review_status, 'approved') = 'approved'
                OPTIONAL MATCH (d:SourceDocument)-[:HAS_VERSION]->(v:DocumentVersion {version_id: r.version_id})
                RETURN r.rel_id AS rel_id,
                       type(r) AS relation_type,
                       src.entity_id AS source_entity_id,
                       coalesce(src.name, src.entity_id) AS source_name,
                       head(labels(src)) AS source_label,
                       tgt.entity_id AS target_entity_id,
                       coalesce(tgt.name, tgt.entity_id) AS target_name,
                       head(labels(tgt)) AS target_label,
                       coalesce(r.version_id, '') AS version_id,
                       coalesce(d.title, '') AS document_name,
                       coalesce(r.source_chunk_id, '') AS source_chunk_id,
                       coalesce(r.page_number, 0) AS page_number,
                       coalesce(r.evidence_quote, '') AS evidence_quote,
                       coalesce(r.extraction_type, 'extracted') AS extraction_type,
                       coalesce(r.review_status, 'approved') AS review_status
                ORDER BY r.rel_id ASC
                LIMIT $pool_limit
                """,
                pool_limit=pool_limit,
            )
            return [PendingGraphRelationItem(**dict(row)) async for row in res]

    try:
        pool = await retry_with_backoff(
            lambda: asyncio.wait_for(_fetch_pool(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
    except AuthError as exc:
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database authentication failed.") from exc
    except (ServiceUnavailable, Neo4jError, OSError, TimeoutError) as exc:
        logger.warning("Neo4j unavailable sampling graph edges: %s", type(exc).__name__)
        raise AppError(503, "NEO4J_UNAVAILABLE", "Neo4j database is currently unavailable.") from exc
    finally:
        await driver.close()

    if len(pool) <= limit:
        return pool
    rng = random.Random(seed)
    return rng.sample(pool, limit)
