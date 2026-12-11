"""Student FAQ question-answering endpoint."""

from datetime import date

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator

from app.core.config import Settings, get_settings
from app.services.qa import AskResponse, answer_student_question

router = APIRouter(prefix="/api/v1", tags=["Student FAQ"])


class AskRequest(BaseModel):
    """Input payload for student FAQ queries with optional year/program context."""

    question: str = Field(min_length=3, max_length=500)
    academic_year: str | None = Field(default=None, max_length=16)
    program: str | None = Field(default=None, max_length=32)
    as_of_date: str | None = Field(default=None, max_length=16)

    @field_validator("as_of_date")
    @classmethod
    def validate_as_of_date(cls, value: str | None) -> str | None:
        """Ensure optional as_of_date is a valid ISO YYYY-MM-DD date."""
        if value is None or not value.strip():
            return None
        return date.fromisoformat(value.strip()).isoformat()


@router.post(
    "/ask",
    response_model=AskResponse,
    summary="Ask a student FAQ question",
    description=(
        "Retrieves active, effective, and applicable evidence chunks from Neo4j "
        "(vector + keyword hybrid search), applies category authority policy, "
        "flags unresolved conflicts, and returns verified citations."
    ),
)
async def ask_question(
    payload: AskRequest,
    settings: Settings = Depends(get_settings),
) -> AskResponse:
    """Answer a student question strictly from active, valid ingested PDFs."""
    return await answer_student_question(
        question=payload.question,
        settings=settings,
        academic_year=payload.academic_year,
        program=payload.program,
        as_of_date=payload.as_of_date,
    )
