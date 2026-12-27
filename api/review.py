import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ghostwriter import review_memory

router = APIRouter(prefix="/review", tags=["review"])


class FeedbackInput(BaseModel):
    document_id: str = Field(min_length=1, max_length=200)
    section_index: int = Field(ge=0)
    source_text: str = Field(max_length=100_000)
    draft_text: str = Field(min_length=1, max_length=100_000)
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    note: str = Field(default="", max_length=3000)
    preferred_text: str = Field(default="", max_length=20_000)


class ApprovalInput(BaseModel):
    document_id: str = Field(min_length=1, max_length=200)
    section_index: int = Field(ge=0)
    feedback_ids: list[str] = Field(max_length=100)
    final_text: str = Field(max_length=100_000)


@router.post("/feedback", status_code=201)
def save_feedback(data: FeedbackInput):
    try:
        feedback_id = review_memory.record_feedback(
            data.document_id, data.section_index, data.source_text, data.draft_text,
            data.start, data.end, data.note, data.preferred_text,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"id": feedback_id, "status": "recorded"}


@router.post("/feedback/approve")
def approve_feedback(data: ApprovalInput):
    count = review_memory.approve_feedback(
        data.feedback_ids, data.document_id, data.section_index, data.final_text,
    )
    return {"reviewed": count}


@router.get("/feedback/{feedback_id}")
def feedback_status(feedback_id: str):
    row = review_memory.get_feedback(feedback_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Feedback not found.")
    return {
        "id": row["id"],
        "status": row["status"],
        "replacement": row["replacement"] if row["status"] in ("repaired", "approved") else "",
        "error": row["error"],
    }


@router.post("/feedback/{feedback_id}/repair", status_code=202)
async def repair_feedback(feedback_id: str, use_examples: bool = False):
    if review_memory.get_feedback(feedback_id) is None:
        raise HTTPException(status_code=404, detail="Feedback not found.")
    if review_memory.begin_repair(feedback_id):
        asyncio.create_task(asyncio.to_thread(review_memory.repair_feedback, feedback_id, use_examples))
    return {"id": feedback_id, "status": "running"}
