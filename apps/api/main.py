import json
import logging
from functools import partial
from datetime import date
from fastapi import Depends, Form, FastAPI, HTTPException, UploadFile
from fastapi import Path as PathParameter
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi import Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StrictInt
from apps.api.agent_turn import AgentTurnRequest, stream_agent_turn
from apps.api.auth import AuthenticatedUser, get_current_user
from apps.api.flow_debug import pause_flow
from apps.api.routes.auth import router as auth_router
from apps.api.claim_drafts import (
    DraftConflict,
    DraftResponse,
    EmployeeMessage,
    confirm_review,
    get_draft,
    list_user_drafts,
    replace_receipt,
)
from apps.api.claim_threads import ThreadUpdate, prepare_creation, read_thread, save_thread
from apps.api.database import DatabaseUnavailable
from apps.api.policy_review import PolicyInput, PolicyReview, PolicyUnavailable, check_policy, policy_options
from apps.mcp.schemas import PolicyOption, PolicyOptions
from apps.api.receipt_review import ClaimDetails, ReceiptReview, review_receipt
from packages.domain.rules import ClaimEvidence, preview
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4
from packages.documents.formats import detect_receipt_type, validate_receipt
from packages.documents.voucher import PageReceipt, extract_voucher_fields
from packages.llm.gemini_receipts import VisionUnavailable, read_receipt_fields
from packages.llm.groq_receipts import groq_config, read_groq_receipt_fields

app = FastAPI(
    title="Expense claim preview",
    swagger_ui_parameters={"tryItOutEnabled": True},
)
app.include_router(auth_router)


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
def receive_receipt(file: UploadFile, _: AuthenticatedUser = Depends(get_current_user)):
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
def extract_receipt(receipt_id: ReceiptId, _: AuthenticatedUser = Depends(get_current_user)) -> list[PageReceipt]:
    return read_saved_receipt(receipt_id)


@app.post("/receipts/{receipt_id}/review")
def review_uploaded_receipt(
    receipt_id: ReceiptId,
    claim: ClaimDetails,
    _: AuthenticatedUser = Depends(get_current_user),
) -> ReceiptReview:
    return review_receipt(read_saved_receipt(receipt_id), claim)


def read_saved_receipt(receipt_id: str) -> list[PageReceipt]:
    receipt_path = RECEIPT_DIR / UUID(receipt_id).hex
    try:
        with receipt_path.open("rb") as source:
            media_type = detect_receipt_type(source)
            api_key, model = groq_config("vision")
            if api_key:
                try:
                    reader = partial(read_groq_receipt_fields, api_key=api_key, model=model)
                    vision_source = "groq"
                    if media_type != "application/pdf":
                        fields = reader(source.read(), media_type=media_type).model_dump(exclude_none=True)
                        return [PageReceipt(
                            page_number=1,
                            source=vision_source if fields else "unreadable",
                            **fields,
                        )]
                    return extract_voucher_fields(source, reader, vision_source=vision_source)
                except VisionUnavailable as groq_exc:
                    logging.getLogger(__name__).warning("Groq receipt vision unavailable (%s); trying Gemini fallback.", groq_exc)
                    source.seek(0)
            vision_source = "gemini"
            if media_type != "application/pdf":
                fields = read_receipt_fields(source.read(), media_type=media_type).model_dump(exclude_none=True)
                return [PageReceipt(
                    page_number=1,
                    source=vision_source if fields else "unreadable",
                    **fields,
                )]
            return extract_voucher_fields(source, read_receipt_fields, vision_source=vision_source)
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


def _assert_draft_access(draft: DraftResponse, user: AuthenticatedUser) -> DraftResponse:
    owner_id = getattr(draft, "user_id", None)
    if owner_id is not None and owner_id != user.user_id and user.role_name != "super_admin":
        raise HTTPException(403, "You do not have access to this claim draft.")
    return draft


def _assert_branch_access(branch_id: int | None, user: AuthenticatedUser) -> None:
    if branch_id is not None and not user.can_access_branch(branch_id):
        raise HTTPException(403, "You do not have access to the selected branch.")


def _scope_options_for_user(options: PolicyOptions, user: AuthenticatedUser) -> PolicyOptions:
    if user.branch_scope == "all":
        return options
    return PolicyOptions(
        expenses=options.expenses,
        branches=[PolicyOption(id=b.id, name=b.name) for b in user.branches],
    )


@app.get("/claims/drafts")
def list_my_drafts(user: AuthenticatedUser = Depends(get_current_user)) -> list[dict]:
    return list_user_drafts(user.user_id)


@app.post("/agent/turn/stream")  # Register this function for POST /agent/turn/stream
async def unified_agent_turn(  # Async endpoint that runs one chat turn with the agent
    body: AgentTurnRequest,  # Request body: message, draft_id, receipt_id, revision, history
    user: AuthenticatedUser = Depends(get_current_user),  # The logged-in user (rejects the request if not logged in)
) -> StreamingResponse:  # Returns a response that is sent piece by piece
    async def events():  # Generator that produces the stream, one line per event
        try:  # Catch errors and send them as events
            async for event in stream_agent_turn(body, user):  # Run the agent and receive its events
                yield json.dumps(event) + "\n"  # Send each event as one JSON line
        except HTTPException as exc:  # An HTTP error raised by the agent...
            yield json.dumps({"type": "error", "status": exc.status_code, "message": str(exc.detail)}) + "\n"  # ...send it with its own status code
        except DraftConflict as exc:  # The draft changed meanwhile...
            yield json.dumps({"type": "error", "status": 409, "message": str(exc)}) + "\n"  # ...send 409 so the browser reloads the draft
        except (DatabaseUnavailable, VisionUnavailable) as exc:  # Database or vision AI is down...
            yield json.dumps({"type": "error", "status": 503, "message": str(exc)}) + "\n"  # ...send 503 (service unavailable)
        except Exception as exc:  # Any other unexpected error...
            logging.getLogger(__name__).error("Unified agent turn failed (%s)", type(exc).__name__)  # ...log only the error type
            yield json.dumps({"type": "error", "status": 500, "message": "Could not process your request. Try again."}) + "\n"  # ...send a generic 500 message without internal details

    return StreamingResponse(  # Start streaming the response
        events(),  # Calls the generator above
        media_type="application/x-ndjson",  # Format: newline-delimited JSON
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},  # Ask for no caching and no proxy buffering, so events can arrive immediately
    )  # End of response


@app.get("/claims/drafts/{draft_id}")
def load_claim_draft(draft_id: UUID, user: AuthenticatedUser = Depends(get_current_user)) -> DraftResponse:
    draft = get_draft(draft_id)
    if draft is None:
        raise HTTPException(404, "Claim draft not found.")
    return _assert_draft_access(draft, user)


@app.get("/claims/policy-options")
async def get_policy_options(user: AuthenticatedUser = Depends(get_current_user)) -> PolicyOptions:
    try:
        options = await policy_options()
        return _scope_options_for_user(options, user)
    except PolicyUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc


@app.post("/claims/drafts/{draft_id}/policy-check")
async def check_draft_policy(
    draft_id: UUID,
    body: PolicyInput,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PolicyReview:
    draft = _assert_draft_access(await run_in_threadpool(load_claim_draft, draft_id, user), user)
    _assert_branch_access(body.branch_id, user)
    result = await check_policy(draft, body)
    latest = _assert_draft_access(await run_in_threadpool(load_claim_draft, draft_id, user), user)
    if latest.revision != draft.revision:
        raise DraftConflict("The draft changed. Refresh and check policy again.")
    return result

class ConfirmReviewInput(PolicyInput):
    confirmation: Literal["Confirm draft"]
    reviewed_budget: str


@app.post("/claims/drafts/{draft_id}/confirm-review")
async def confirm_draft_review(
    draft_id: UUID,
    body: ConfirmReviewInput,
    user: AuthenticatedUser = Depends(get_current_user),
):
    draft = _assert_draft_access(await run_in_threadpool(load_claim_draft, draft_id, user), user)
    _assert_branch_access(body.branch_id, user)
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
def get_claim_thread(draft_id: UUID, user: AuthenticatedUser = Depends(get_current_user)):
    _assert_draft_access(load_claim_draft(draft_id, user), user)
    return read_thread(draft_id)


@app.post("/claims/drafts/{draft_id}/thread")
def save_claim_thread(draft_id: UUID, body: ThreadUpdate, user: AuthenticatedUser = Depends(get_current_user)):
    _assert_draft_access(load_claim_draft(draft_id, user), user)
    save_thread(draft_id, body)
    return {"saved": True}


class RejectDraftInput(BaseModel):
    revision: int
    stage: Literal["review", "creation"]


@app.post("/claims/drafts/{draft_id}/reject")
def reject_draft(draft_id: UUID, body: RejectDraftInput, user: AuthenticatedUser = Depends(get_current_user)) -> DraftResponse:
    pause_flow("reject")
    draft = _assert_draft_access(load_claim_draft(draft_id, user), user)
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
async def prepare_claim_creation(
    draft_id: UUID,
    body: CreationReply,
    user: AuthenticatedUser = Depends(get_current_user),
):
    draft = _assert_draft_access(await run_in_threadpool(load_claim_draft, draft_id, user), user)
    if draft.revision != body.revision or not draft.messages[-1].content.startswith("Draft review confirmed for INR "):
        raise DraftConflict("Confirm the current draft before preparing claim creation.")
    pause_flow("creation_approval")
    message = await prepare_creation(draft, body.message, user=user)
    threads = await run_in_threadpool(read_thread, draft_id)
    state = next((row["state"] for row in threads if row["revision"] == body.revision), {})
    return {"message": message, "created": bool((state.get("creation") or {}).get("claim_id"))}


class ExceptionDecisionInput(BaseModel):
    revision: int
    decision: Literal["approve_exception", "request_employee_fix", "reject"]
    note: EmployeeMessage | None = None


@app.post("/claims/drafts/{draft_id}/exception-decision")
def record_exception_decision(
    draft_id: UUID,
    body: ExceptionDecisionInput,
    user: AuthenticatedUser = Depends(get_current_user),
) -> DraftResponse:
    draft = _assert_draft_access(load_claim_draft(draft_id, user), user)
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
def get_draft_receipt(draft_id: UUID, user: AuthenticatedUser = Depends(get_current_user)) -> FileResponse:
    draft = _assert_draft_access(load_claim_draft(draft_id, user), user)
    path = RECEIPT_DIR / draft.receipt_id.hex
    try:
        with path.open("rb") as source:
            media_type = detect_receipt_type(source)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Receipt not found.") from exc
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-store"})


@app.post("/claims/drafts/{draft_id}/receipt")
def replace_draft_receipt(
    draft_id: UUID,
    file: UploadFile,
    revision: Annotated[int, Form()],
    user: AuthenticatedUser = Depends(get_current_user),
):
    draft = _assert_draft_access(load_claim_draft(draft_id, user), user)
    if draft.revision != revision:
        raise DraftConflict("The draft changed. Reload before replacing its receipt.")
    uploaded = receive_receipt(file, user)
    receipt_id = UUID(uploaded["receipt_id"])
    try:
        pages = read_saved_receipt(receipt_id.hex)
        if not any(page.source != "unreadable" for page in pages):
            raise HTTPException(422, "The replacement could not be read. Upload a clearer receipt.")
        return replace_receipt(draft, receipt_id, pages)
    except (HTTPException, DraftConflict):
        (RECEIPT_DIR / receipt_id.hex).unlink(missing_ok=True)
        raise
