"""Idempotent Neo4j schema setup (unique constraints, vector index, full-text index)."""

import asyncio
import logging

from neo4j import AsyncDriver, AsyncGraphDatabase
from neo4j.exceptions import Neo4jError, ServiceUnavailable

from app.core.config import Settings
from app.services.health import retry_with_backoff

logger = logging.getLogger(__name__)

CONSTRAINT_STATEMENTS: tuple[str, ...] = (
    (
        "CREATE CONSTRAINT source_doc_id_unique IF NOT EXISTS "
        "FOR (d:SourceDocument) REQUIRE d.doc_id IS UNIQUE"
    ),
    (
        "CREATE CONSTRAINT doc_version_id_unique IF NOT EXISTS "
        "FOR (v:DocumentVersion) REQUIRE v.version_id IS UNIQUE"
    ),
    (
        "CREATE CONSTRAINT text_chunk_id_unique IF NOT EXISTS "
        "FOR (c:TextChunk) REQUIRE c.chunk_id IS UNIQUE"
    ),
    (
        "CREATE CONSTRAINT rule_entity_id_unique IF NOT EXISTS "
        "FOR (n:Rule) REQUIRE n.entity_id IS UNIQUE"
    ),
    (
        "CREATE CONSTRAINT attendance_entity_id_unique IF NOT EXISTS "
        "FOR (n:AttendanceRequirement) REQUIRE n.entity_id IS UNIQUE"
    ),
    (
        "CREATE CONSTRAINT fee_entity_id_unique IF NOT EXISTS "
        "FOR (n:Fee) REQUIRE n.entity_id IS UNIQUE"
    ),
    (
        "CREATE CONSTRAINT deadline_entity_id_unique IF NOT EXISTS "
        "FOR (n:Deadline) REQUIRE n.entity_id IS UNIQUE"
    ),
    (
        "CREATE CONSTRAINT program_entity_id_unique IF NOT EXISTS "
        "FOR (n:Program) REQUIRE n.entity_id IS UNIQUE"
    ),
)

FULLTEXT_INDEX_STATEMENT = (
    "CREATE FULLTEXT INDEX chunk_text_fulltext IF NOT EXISTS "
    "FOR (c:TextChunk) ON EACH [c.text]"
)


def vector_index_statement(dimensions: int) -> str:
    """Build the CREATE VECTOR INDEX DDL statement from a validated integer dimension."""
    if dimensions < 64 or dimensions > 4096:
        raise ValueError(f"Unsupported embedding dimension: {dimensions}")
    return (
        "CREATE VECTOR INDEX chunk_embeddings IF NOT EXISTS "
        "FOR (c:TextChunk) ON (c.embedding) "
        "OPTIONS {indexConfig: {"
        f"`vector.dimensions`: {int(dimensions)}, "
        "`vector.similarity_function`: 'cosine'"
        "}}"
    )


async def ensure_neo4j_schema(driver: AsyncDriver, settings: Settings) -> list[str]:
    """Create constraints, vector index, and full-text index if they do not exist."""
    statements = [
        *CONSTRAINT_STATEMENTS,
        vector_index_statement(settings.ollama_embed_dimensions),
        FULLTEXT_INDEX_STATEMENT,
    ]

    async def _run_ddl() -> list[str]:
        async with driver.session(database=settings.neo4j_database) as session:
            for stmt in statements:
                await session.run(stmt)
            # Wait briefly so newly created indexes finish populating before queries run.
            await session.run("CALL db.awaitIndexes(10)")
            result = await session.run(
                "SHOW INDEXES YIELD name, type, state RETURN name, type, state ORDER BY name"
            )
            records = [
                f"{record['name']} ({record['type']}): {record['state']}"
                async for record in result
            ]
            return records

    try:
        indexes = await retry_with_backoff(
            lambda: asyncio.wait_for(_run_ddl(), timeout=15.0),
            max_retries=settings.neo4j_max_retries,
            retryable_exceptions=(OSError, TimeoutError, ServiceUnavailable),
        )
        logger.info("Neo4j schema verified", extra={"context": {"index_count": len(indexes)}})
        return indexes
    except Neo4jError:
        logger.exception("Failed to initialize Neo4j schema")
        raise


async def init_neo4j_from_settings(settings: Settings) -> list[str]:
    """Open a temporary Neo4j driver, ensure schema exists, and close cleanly."""
    if not settings.neo4j_password.strip():
        raise ValueError("NEO4J_PASSWORD is not configured in environment.")
    driver = AsyncGraphDatabase.driver(
        settings.neo4j_uri,
        auth=(settings.neo4j_user, settings.neo4j_password),
        connection_timeout=settings.neo4j_connect_timeout_seconds,
    )
    try:
        return await ensure_neo4j_schema(driver, settings)
    finally:
        await driver.close()
