"""Protected admin endpoints for inspecting extracted graph facts and reviewing inferred edges."""

from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.api.deps import require_admin
from app.core.config import Settings, get_settings
from app.db.neo4j_graph import (
    PendingGraphRelationItem,
    VersionGraphResponse,
    get_version_graph_summary,
    list_pending_graph_relationships,
    review_graph_relationship,
)
from app.services.auth import AdminUser

router = APIRouter(prefix="/api/v1/admin", tags=["Admin Knowledge Graph"])


class PendingGraphRelationsResponse(BaseModel):
    """Paginated list of inferred relationships waiting for admin approval."""

    total: int
    limit: int
    offset: int
    items: list[PendingGraphRelationItem] = Field(default_factory=list)


class ReviewGraphRelationRequest(BaseModel):
    """Admin decision on a pending inferred relationship."""

    decision: Literal["approved", "rejected"]


@router.get(
    "/graph/pending",
    response_model=PendingGraphRelationsResponse,
    summary="List inferred graph relationships pending admin review",
    description=(
        "Shows both endpoint entity names, relation type, page number, and evidence quote "
        "so an administrator can quickly approve or reject inferred relationships."
    ),
)
async def get_pending_graph_relations(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    _admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> PendingGraphRelationsResponse:
    """List pending_review inferred edges."""
    total, items = await list_pending_graph_relationships(
        settings=settings,
        limit=limit,
        offset=offset,
    )
    return PendingGraphRelationsResponse(
        total=total,
        limit=limit,
        offset=offset,
        items=items,
    )


@router.post(
    "/graph/relationships/{rel_id}/review",
    response_model=PendingGraphRelationItem,
    summary="Approve or reject a pending inferred relationship",
)
async def review_pending_graph_relation(
    rel_id: str,
    payload: ReviewGraphRelationRequest,
    admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> PendingGraphRelationItem:
    """Record admin review decision for an inferred relationship."""
    return await review_graph_relationship(
        settings=settings,
        rel_id=rel_id,
        decision=payload.decision,
        admin_username=admin.username,
    )


@router.get(
    "/versions/{version_id}/graph",
    response_model=VersionGraphResponse,
    summary="Inspect extracted entities, relationships, and provenance for a version",
)
async def get_version_graph(
    version_id: str,
    _admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> VersionGraphResponse:
    """Return all entities and edges linked to a DocumentVersion."""
    return await get_version_graph_summary(
        settings=settings,
        version_id=version_id,
    )
