import json
import logging
from functools import partial
from collections.abc import Iterator
from datetime import date
from fastapi import Form, FastAPI, HTTPException, UploadFile
from fastapi import Path as PathParameter
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi import Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StrictInt
from apps.api.flow_debug import pause_flow
from apps.api.claim_drafts import (
    EmployeeMessage,
    confirm_review,
    replace_receipt,
    DraftConflict,
    DraftResponse,
    ReplyToDraft,
    StartDraft,
    create_draft,
    find_draft_for_receipt,
    get_draft,
    update_draft,
)
from apps.api.claim_threads import ThreadUpdate, prepare_creation, read_thread, route_policy_reply, save_thread
from apps.api.database import DatabaseUnavailable
from apps.api.policy_agent import PolicyProgress, choose_policy_action, initial_policy_progress
from apps.api.policy_resolution import match_expense_reply, resolve_inputs
from apps.api.policy_review import PolicyInput, PolicyReview, PolicyUnavailable, check_policy, policy_options
from apps.mcp.schemas import PolicyOptions
from packages.llm.claim_messages import interpret_claim_message
from apps.api.receipt_review import ClaimDetails, ReceiptReview, review_receipt
from packages.domain.rules import ClaimEvidence, preview
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4
from packages.documents.formats import detect_receipt_type, validate_receipt
from packages.documents.triage import triage_document
from packages.documents.voucher import PageReceipt, extract_voucher_fields
from apps.worker.agent_runner import ExpenseClaimAgentRunner
from packages.llm.gemini_receipts import VisionUnavailable, read_receipt_fields
from packages.llm.groq_receipts import groq_config, read_groq_receipt_fields

app = FastAPI(
    title="Expense claim preview",
    swagger_ui_parameters={"tryItOutEnabled": True},
)


WEB_ROOT = Path(__file__).resolve().parents[1] / "web" / "static"
app.mount("/receipt-ui", StaticFiles(directory=WEB_ROOT), name="receipt-ui")


@app.get("/", include_in_schema=False)
def web_home() -> FileResponse:
    return FileResponse(WEB_ROOT / "index.html")


class PreviewRequest(BaseModel):
    bill_date: date
    claimed_paise: StrictInt
    extracted_paise: StrictInt
    documents: frozenset[str]


@app.post("/claims/preview")
def preview_claim(body: PreviewRequest):
    return preview(ClaimEvidence(**body.model_dump()), date.today())

RECEIPT_DIR = Path(__file__).resolve().parents[2] / "receipts"
MAX_RECEIPT_BYTES = 10 * 1024 * 1024
CHUNK_SIZE = 64 * 1024


@app.post("/receipts", status_code=201)
def receive_receipt(file: UploadFile):
    pause_flow("upload")
    receipt_id = uuid4().hex
    RECEIPT_DIR.mkdir(exist_ok=True)
    receipt_path = RECEIPT_DIR / receipt_id
    size_bytes = 0

    with receipt_path.open("xb") as saved_file:
        try:
            while chunk := file.file.read(CHUNK_SIZE):
                size_bytes += len(chunk)
                if size_bytes > MAX_RECEIPT_BYTES:
                    raise HTTPException(413, "The receipt exceeds 10 MiB.")
                saved_file.write(chunk)

            if size_bytes == 0:
                raise HTTPException(400, "The uploaded receipt is empty.")

            try:
                validate_receipt(file.file)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception:
            saved_file.close()
            receipt_path.unlink()
            raise

    return {
        "receipt_id": receipt_id,
        "filename": file.filename,
        "size_bytes": size_bytes,
    }


ReceiptId = Annotated[
    str,
    PathParameter(
        pattern=r"^(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})$",
        description="Paste the receipt_id from the upload response without quotation marks.",
    ),
]


@app.post("/receipts/{receipt_id}/extract")
def extract_receipt(receipt_id: ReceiptId) -> list[PageReceipt]:
    return read_saved_receipt(receipt_id)


@app.post("/receipts/{receipt_id}/review")
def review_uploaded_receipt(receipt_id: ReceiptId, claim: ClaimDetails) -> ReceiptReview:
    return review_receipt(read_saved_receipt(receipt_id), claim)


def read_saved_receipt(receipt_id: str) -> list[PageReceipt]:
    receipt_path = RECEIPT_DIR / UUID(receipt_id).hex
    try:
        with receipt_path.open("rb") as source:
            media_type = detect_receipt_type(source)
            api_key, model = groq_config()
            reader = partial(read_groq_receipt_fields, api_key=api_key, model=model) if api_key else read_receipt_fields
            vision_source = "groq" if api_key else "gemini"
            if media_type != "application/pdf":
                fields = reader(source.read(), media_type=media_type).model_dump(exclude_none=True)
                return [PageReceipt(
                    page_number=1,
                    source=vision_source if fields else "unreadable",
                    **fields,
                )]
            return extract_voucher_fields(source, reader, vision_source=vision_source)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Receipt not found.") from exc
    except VisionUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc


@app.exception_handler(DatabaseUnavailable)
async def database_unavailable(_: Request, error: DatabaseUnavailable) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(error)})


@app.exception_handler(VisionUnavailable)
async def vision_unavailable(_: Request, error: VisionUnavailable) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(error)})


@app.exception_handler(DraftConflict)
async def draft_conflict(_: Request, error: DraftConflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(error)})


@app.post("/claims/drafts")
def start_claim_draft(request: StartDraft) -> DraftResponse:
    return next(event for event in start_draft_steps(request) if isinstance(event, DraftResponse))


def start_draft_steps(request: StartDraft) -> Iterator[str | DraftResponse]:
    yield "Looking up the receipt's draft…"
    existing = find_draft_for_receipt(request.receipt_id)
    if existing is not None:
        yield existing
        return
    pause_flow("draft_start")
    yield "Reading the receipt and extracting fields…"
    pages = read_saved_receipt(request.receipt_id.hex)
    pause_flow("receipt_read")
    yield "Interpreting your claim message…"
    changes = interpret_claim_message(request.message)
    pause_flow("message_read")
    yield "Checking the amount and saving the draft…"
    yield create_draft(request, changes, pages)


@app.get("/claims/drafts/{draft_id}")
def load_claim_draft(draft_id: UUID) -> DraftResponse:
    draft = get_draft(draft_id)
    if draft is None:
        raise HTTPException(404, "Claim draft not found.")
    return draft


@app.post("/claims/drafts/{draft_id}/messages")
def reply_to_claim_draft(draft_id: UUID, request: ReplyToDraft) -> DraftResponse:
    return next(event for event in reply_draft_steps(draft_id, request) if isinstance(event, DraftResponse))


def reply_draft_steps(draft_id: UUID, request: ReplyToDraft) -> Iterator[str | DraftResponse]:
    yield "Loading your saved draft and receipt details…"
    draft = load_claim_draft(draft_id)
    if request.revision != draft.revision:
        raise DraftConflict("The draft changed in another request. Reload it and check the latest reply.")
    yield "Interpreting your reply…"
    changes = interpret_claim_message(request.message, draft.messages[-1].content)
    pause_flow("draft_reply")
    yield "Rechecking the amount and saving your reply…"
    yield update_draft(draft, request, changes)


def stream_draft(steps: Iterator[str | DraftResponse]) -> StreamingResponse:
    def events() -> Iterator[str]:
        try:
            for step in steps:
                if isinstance(step, str):
                    event = {"type": "progress", "message": step}
                else:
                    event = {"type": "result", "draft": step.model_dump(mode="json")}
                yield json.dumps(event) + "\n"
        except Exception as exc:
            if isinstance(exc, HTTPException):
                code, message = exc.status_code, exc.detail
            elif isinstance(exc, DraftConflict):
                code, message = 409, str(exc)
            elif isinstance(exc, (DatabaseUnavailable, VisionUnavailable)):
                code, message = 503, str(exc)
            else:
                logging.getLogger(__name__).error("Draft stream failed (%s)", type(exc).__name__)
                code, message = 500, "The draft could not be processed. Try again."
            yield json.dumps({"type": "error", "status": code, "message": message}) + "\n"

    return StreamingResponse(
        events(), media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/claims/drafts/stream")
def stream_new_draft(request: StartDraft) -> StreamingResponse:
    return stream_draft(start_draft_steps(request))


@app.post("/claims/drafts/{draft_id}/messages/stream")
def stream_draft_reply(draft_id: UUID, request: ReplyToDraft) -> StreamingResponse:
    return stream_draft(reply_draft_steps(draft_id, request))

@app.get("/claims/policy-options")
async def get_policy_options() -> PolicyOptions:
    try:
        return await policy_options()
    except PolicyUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc


class ExpenseReply(BaseModel):
    message: EmployeeMessage


@app.post("/claims/resolve-expense-type")
async def resolve_expense_type(body: ExpenseReply) -> dict:
    options = await get_policy_options()
    selected = await run_in_threadpool(match_expense_reply, body.message, options)
    return {"expense_id": selected}


@app.post("/claims/drafts/{draft_id}/resolve-policy")
async def resolve_draft_policy(
    draft_id: UUID, revision: int, progress: PolicyProgress | None = None,
) -> dict:
    draft = await run_in_threadpool(load_claim_draft, draft_id)
    if draft.revision != revision or draft.status != "ready_for_policy":
        raise DraftConflict("Refresh the draft before checking policy.")

    inputs = progress if progress is not None else initial_policy_progress(draft)
    choice = await run_in_threadpool(choose_policy_action, draft, inputs, can_resolve=True)
    options = await get_policy_options() if progress is None or choice.action == "resolve_details" else None
    actions = [choice.action]
    if choice.action == "resolve_details" and options is not None:
        resolved = await run_in_threadpool(resolve_inputs, draft, options)
        next_field = resolved.pop("next_field", None)
        inputs = PolicyProgress.model_validate({**resolved, **inputs.model_dump(exclude_none=True)})
        choice = await run_in_threadpool(
            choose_policy_action, draft, inputs, can_resolve=False, suggested_field=next_field,
        )
        actions.append(choice.action)

    pause_flow("policy_inputs")
    result = None
    if choice.action == "check_policy":
        result = await check_policy(draft, PolicyInput(revision=revision, **inputs.model_dump()))
    latest = await run_in_threadpool(load_claim_draft, draft_id)
    if latest.revision != revision:
        raise DraftConflict("The draft changed during policy validation.")
    values = inputs.model_dump(exclude_defaults=True)
    values.update(expense_id=inputs.expense_id, branch_id=inputs.branch_id, receipt_date=inputs.receipt_date)
    return {"options": options, "inputs": values, "result": result,
            "next_field": choice.field, "agent_actions": actions}


@app.post("/claims/drafts/{draft_id}/policy-check")
async def check_draft_policy(draft_id: UUID, body: PolicyInput) -> PolicyReview:
    draft = await run_in_threadpool(load_claim_draft, draft_id)
    result = await check_policy(draft, body)
    latest = await run_in_threadpool(load_claim_draft, draft_id)
    if latest.revision != draft.revision:
        raise DraftConflict("The draft changed. Refresh and check policy again.")
    return result

class ConfirmReviewInput(PolicyInput):
    confirmation: Literal["Confirm draft"]
    reviewed_budget: str


@app.post("/claims/drafts/{draft_id}/confirm-review")
async def confirm_draft_review(draft_id: UUID, body: ConfirmReviewInput):
    draft = await run_in_threadpool(load_claim_draft, draft_id)
    result = await check_policy(draft, body)
    pause_flow("review_confirmation")
    if not result.budget or result.budget.status not in ("within_budget", "exception_required") or result.budget.message != body.reviewed_budget:
        raise HTTPException(409, "The checks changed. Review the latest results before confirming.")
    exception_note = " Budget exception approval will be requested." if result.budget.status == "exception_required" else ""
    summary = (
        f"Draft review confirmed for INR {draft.claimed_paise / 100:,.2f}, expense ID {body.expense_id}, "
        f"branch ID {body.branch_id}, dated {body.receipt_date}. {result.budget.message}{exception_note} "
        "The claim is still a draft."
    )
    return await run_in_threadpool(
        confirm_review,
        draft_id,
        body.revision,
        summary,
        {**body.model_dump(mode="json", exclude={"confirmation", "reviewed_budget"}),
         "review_confirmed": True},
    )




@app.get("/claims/drafts/{draft_id}/thread")
def get_claim_thread(draft_id: UUID):
    load_claim_draft(draft_id)
    return read_thread(draft_id)


@app.post("/claims/drafts/{draft_id}/thread")
def save_claim_thread(draft_id: UUID, body: ThreadUpdate):
    save_thread(draft_id, body)
    return {"saved": True}


@app.post("/claims/drafts/{draft_id}/route-policy-reply")
async def route_claim_reply(draft_id: UUID, body: ThreadUpdate):
    draft = await run_in_threadpool(load_claim_draft, draft_id)
    if draft.revision != body.revision:
        raise DraftConflict("The draft changed. Reload the conversation.")
    return await route_policy_reply(draft, body)

class RejectDraftInput(BaseModel):
    revision: int
    stage: Literal["review", "creation"]


@app.post("/claims/drafts/{draft_id}/reject")
def reject_draft(draft_id: UUID, body: RejectDraftInput) -> DraftResponse:
    pause_flow("reject")
    draft = load_claim_draft(draft_id)
    if draft.revision != body.revision or draft.status != "ready_for_policy":
        raise DraftConflict("Reload the current draft before recording a decision.")
    if body.stage == "creation":
        state = next((row["state"] for row in read_thread(draft_id)
                      if row["revision"] == body.revision), {})
        if state.get("creation"):
            raise DraftConflict("A creation attempt is already recorded. Refresh the draft.")
    label = "Reject review" if body.stage == "review" else "Reject creation"
    return confirm_review(
        draft_id, body.revision,
        "Decision saved. The draft is still available. Send a change to review it again.",
        {"rejected_stage": body.stage}, action=label,
    )


class CreationReply(BaseModel):
    revision: int
    decision: Literal["approve"]
    message: EmployeeMessage | None = None


@app.post("/claims/drafts/{draft_id}/prepare-creation")
async def prepare_claim_creation(draft_id: UUID, body: CreationReply):
    draft = await run_in_threadpool(load_claim_draft, draft_id)
    if draft.revision != body.revision or not draft.messages[-1].content.startswith("Draft review confirmed for INR "):
        raise DraftConflict("Confirm the current draft before preparing claim creation.")
    pause_flow("creation_approval")
    message = await prepare_creation(draft, body.message)
    threads = await run_in_threadpool(read_thread, draft_id)
    state = next((row["state"] for row in threads if row["revision"] == body.revision), {})
    return {"message": message, "created": bool((state.get("creation") or {}).get("claim_id"))}

class AgentRunInput(BaseModel):
    revision: int
    inputs: dict = {}
    use_tool_loop: bool = True


@app.post("/claims/drafts/{draft_id}/agent-run/stream")
async def stream_agent_run(draft_id: UUID, body: AgentRunInput) -> StreamingResponse:
    draft = await run_in_threadpool(load_claim_draft, draft_id)
    if draft.revision != body.revision:
        raise DraftConflict("The draft changed. Reload before running the agent.")
    runner = ExpenseClaimAgentRunner()

    async def events():
        try:
            async for event in runner.stream_run(
                draft, existing_inputs=body.inputs, use_tool_loop=body.use_tool_loop,
            ):
                yield json.dumps(event) + "\n"
        except Exception as exc:
            logging.getLogger(__name__).error("Agent run failed (%s)", type(exc).__name__)
            yield json.dumps({"type": "error", "status": 500, "message": str(exc)}) + "\n"

    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class ExceptionDecisionInput(BaseModel):
    revision: int
    decision: Literal["approve_exception", "request_employee_fix", "reject"]
    note: EmployeeMessage | None = None


@app.post("/claims/drafts/{draft_id}/exception-decision")
def record_exception_decision(draft_id: UUID, body: ExceptionDecisionInput) -> DraftResponse:
    draft = load_claim_draft(draft_id)
    if draft.revision != body.revision:
        raise DraftConflict("Reload the current draft before recording an exception decision.")
    messages = {
        "approve_exception": "Human reviewer approved the exception. Proceed to confirmation and claim creation.",
        "request_employee_fix": "Human reviewer requested a fix from the employee before proceeding.",
        "reject": "Human reviewer rejected the escalated claim.",
    }
    note = f" Note: {body.note}" if body.note else ""
    return confirm_review(
        draft_id,
        body.revision,
        messages[body.decision] + note,
        {"exception_decision": body.decision, "exception_note": body.note},
        action=f"Exception: {body.decision}",
    )


@app.get("/claims/drafts/{draft_id}/receipt")
def get_draft_receipt(draft_id: UUID) -> FileResponse:
    draft = load_claim_draft(draft_id)
    path = RECEIPT_DIR / draft.receipt_id.hex
    try:
        with path.open("rb") as source:
            media_type = detect_receipt_type(source)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Receipt not found.") from exc
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-store"})


@app.post("/claims/drafts/{draft_id}/receipt")
def replace_draft_receipt(draft_id: UUID, file: UploadFile, revision: Annotated[int, Form()]):
    draft = load_claim_draft(draft_id)
    if draft.revision != revision:
        raise DraftConflict("The draft changed. Reload before replacing its receipt.")
    uploaded = receive_receipt(file)
    receipt_id = UUID(uploaded["receipt_id"])
    try:
        pages = read_saved_receipt(receipt_id.hex)
        if not any(page.source != "unreadable" for page in pages):
            raise HTTPException(422, "The replacement could not be read. Upload a clearer receipt.")
        return replace_receipt(draft, receipt_id, pages)
    except (HTTPException, DraftConflict):
        (RECEIPT_DIR / receipt_id.hex).unlink(missing_ok=True)
        raise
