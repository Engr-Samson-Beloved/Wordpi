import asyncio
import re
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ghostwriter import billing, config, review_memory, usage

router = APIRouter(prefix="/review", tags=["review"])


def _public_usage(job_id, owner=None):
    summary = usage.job_summary(job_id)
    paid = billing.enabled()
    units = summary.get("wallet_charged_units", 0) if paid else summary.get("plan_units", 0)
    result = {
        "enabled": paid,
        "calls": summary.get("calls", 0),
        "output_words": summary.get("output_words", 0),
        "unreported_calls": summary.get("unreported_calls", 0),
        "pi_tokens_used": units,
        "pi_used": float(billing.pi_for_plan_units(units)),
        "cost_estimated": not paid or bool(summary.get("unreported_calls")),
        "charge_ngn": float(billing.ngn_per_pi() * billing.pi_for_plan_units(units)),
    }
    if paid and owner:
        wallet_state = billing.wallet(owner)
        result["wallet_balance_pi"] = wallet_state["balance_pi"]
        result["wallet_balance_units"] = wallet_state["balance_units"]
        result["wallet_balance_ngn"] = wallet_state["balance_ngn"]
    return result


def _paid_user(request, *, create=False):
    if not billing.enabled():
        return None, False
    origin = request.headers.get("origin", "")
    if request.method != "GET" and (not origin or request.url.netloc != urlsplit(origin).netloc):
        raise HTTPException(status_code=403, detail="This request must come from the WordPI workspace.")
    return billing.session_user(request, create=create)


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
def save_feedback(data: FeedbackInput, request: Request, response: Response):
    user_id, created_session = _paid_user(request, create=True)
    try:
        feedback_id = review_memory.record_feedback(
            data.document_id, data.section_index, data.source_text, data.draft_text,
            data.start, data.end, data.note, data.preferred_text, user_id=user_id,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if created_session:
        billing.set_session_cookie(response, user_id, request)
    return {"id": feedback_id, "status": "recorded"}


@router.post("/feedback/approve")
def approve_feedback(data: ApprovalInput, request: Request):
    user_id, _ = _paid_user(request, create=False)
    count = review_memory.approve_feedback(
        data.feedback_ids, data.document_id, data.section_index, data.final_text, user_id=user_id,
    )
    return {"reviewed": count}


@router.get("/feedback/{feedback_id}")
def feedback_status(feedback_id: str, request: Request):
    user_id, _ = _paid_user(request, create=False)
    row = review_memory.get_feedback(feedback_id, user_id=user_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Feedback not found.")
    job_id = "feedback-" + feedback_id
    owner = billing.job_owner(job_id) if billing.enabled() else None
    if owner:
        user_id, _ = billing.session_user(request, create=False)
        if user_id != owner:
            raise HTTPException(status_code=404, detail="Feedback not found.")
    result = {
        "id": row["id"],
        "status": row["status"],
        "replacement": row["replacement"] if row["status"] in ("repaired", "approved") else "",
        "error": re.sub(r"freemodel", "WordPI rewrite service", row["error"], flags=re.IGNORECASE)
            if billing.enabled() and row["error"] else row["error"],
        "usage": _public_usage(job_id, owner),
    }
    return result


@router.post("/feedback/{feedback_id}/repair", status_code=202)
async def repair_feedback(
    feedback_id: str, request: Request, response: Response,
    use_examples: bool = False, model: str | None = None,
):
    user_id, created_session = _paid_user(request, create=True)
    default_model = billing.default_rewrite_model() if billing.enabled() else config.FREEMODEL_MODEL
    selected_model = (model or default_model).strip()
    if billing.enabled():
        if config.LLM_PROVIDER != "freemodel" or not billing.model_supported(selected_model):
            raise HTTPException(status_code=503, detail="Feedback repair is not available right now. Please try again later.")
    if review_memory.get_feedback(feedback_id, user_id=user_id) is None:
        raise HTTPException(status_code=404, detail="Feedback not found.")
    job_id = "feedback-" + feedback_id
    existing_owner = billing.job_owner(job_id) if billing.enabled() else None
    if existing_owner and existing_owner != user_id:
        raise HTTPException(status_code=404, detail="Feedback not found.")
    if review_memory.begin_repair(feedback_id, user_id=user_id):
        async def run_repair():
            with billing.job_context(user_id, job_id, selected_model):
                await asyncio.to_thread(
                    review_memory.repair_feedback, feedback_id, use_examples, user_id
                )

        asyncio.create_task(run_repair())
    result = {"id": feedback_id, "status": "running"}
    if created_session:
        billing.set_session_cookie(response, user_id, request)
    return result
