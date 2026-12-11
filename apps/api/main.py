# ==============================================================================
# MAIN FASTAPI APPLICATION (runs on port 8000)
# ------------------------------------------------------------------------------
# Entry point: uvicorn apps.api.main:app --port 8000
# Flow overview:
#   Browser (apps/web/static/index.html, review.js, policy.js)
#     -> /auth/*            (apps/api/routes/auth.py -> apps/api/auth.py)
#     -> /receipts          (upload & AI vision OCR -> Groq / Gemini)
#     -> /agent/turn/stream (chat turn -> apps/api/agent_turn.py -> LLM + MCP)
#     -> /claims/drafts/*   (confirm review, reject, prepare-creation -> claim_drafts.py / claim_threads.py)
# ==============================================================================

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
from apps.api.agent_turn import AgentTurnRequest, stream_agent_turn  # Unified chat turn engine
from apps.api.auth import AuthenticatedUser, get_current_user  # Cookie/JWT user auth dependency
from apps.api.flow_debug import pause_flow  # Optional pdb breakpoints when EXPENSE_DEBUG_FLOW is set
from apps.api.routes.auth import router as auth_router  # /auth/login, /auth/logout, /auth/me, /auth/active-branch
from apps.api.claim_drafts import (  # Draft DB persistence and amount reconciliation
    DraftConflict,
    DraftResponse,
    EmployeeMessage,
    confirm_review,
    get_draft,
    list_user_drafts,
    replace_receipt,
)
from apps.api.claim_threads import ThreadUpdate, prepare_creation, read_thread, save_thread  # Policy thread + Opera claim creation
from apps.api.database import DatabaseUnavailable  # Raised when PostgreSQL is unreachable
from apps.api.policy_review import PolicyInput, PolicyReview, PolicyUnavailable, check_policy, policy_options  # Policy/budget/duplicate checks
from apps.mcp.schemas import PolicyOption, PolicyOptions  # Shared MCP response schemas
from apps.api.receipt_review import ClaimDetails, ReceiptReview, review_receipt  # Manual-mode receipt review
from packages.domain.rules import ClaimEvidence, preview  # Pure offline claim preview rules (no DB/AI)
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4
from packages.documents.formats import detect_receipt_type, validate_receipt  # Magic-byte file validation (PDF/PNG/JPEG)
from packages.documents.voucher import PageReceipt, extract_voucher_fields  # Page-by-page PDF/image extraction
from packages.llm.gemini_receipts import VisionUnavailable, read_receipt_fields  # Gemini vision fallback
from packages.llm.groq_receipts import groq_config, read_groq_receipt_fields  # Groq vision primary reader

# Create the main FastAPI server instance and attach /auth/* routes from apps/api/routes/auth.py
app = FastAPI(
    title="Expense claim preview",
    swagger_ui_parameters={"tryItOutEnabled": True},
)
app.include_router(auth_router)


# Serve frontend static files (review.js, policy.js, styles.css) under /receipt-ui
WEB_ROOT = Path(__file__).resolve().parents[1] / "web" / "static"
app.mount("/receipt-ui", StaticFiles(directory=WEB_ROOT), name="receipt-ui")


# Home page: opening http://127.0.0.1:8000/ loads apps/web/static/index.html
@app.get("/", include_in_schema=False)
def web_home() -> FileResponse:
    return FileResponse(WEB_ROOT / "index.html")


# Request schema for the standalone offline /claims/preview rule check endpoint
class PreviewRequest(BaseModel):
    bill_date: date
    claimed_paise: StrictInt
    extracted_paise: StrictInt
    documents: frozenset[str]


# Stateless rule preview endpoint -> delegates directly to packages/domain/rules.py:preview()
@app.post("/claims/preview")
def preview_claim(body: PreviewRequest):
    return preview(ClaimEvidence(**body.model_dump()), date.today())

# Local disk folder where uploaded receipt files are saved by their 32-char UUID hex ID
RECEIPT_DIR = Path(__file__).resolve().parents[2] / "receipts"
MAX_RECEIPT_BYTES = 10 * 1024 * 1024  # 10 MiB upload cap
CHUNK_SIZE = 64 * 1024  # Stream upload to disk in 64 KiB chunks


# Called from the browser (review.js) when user uploads/attaches a receipt.
# Validates size + file signature (PDF/PNG/JPEG), writes to ./receipts/<receipt_id>, and returns receipt_id.
@app.post("/receipts", status_code=201)
def receive_receipt(file: UploadFile, _: AuthenticatedUser = Depends(get_current_user)):
    pause_flow("upload")
    receipt_id = uuid4().hex  # Unique file name on disk
    RECEIPT_DIR.mkdir(exist_ok=True)
    receipt_path = RECEIPT_DIR / receipt_id
    size_bytes = 0

    # Open with "xb" (exclusive create) so two uploads can never collide
    with receipt_path.open("xb") as saved_file:
        try:
            while chunk := file.file.read(CHUNK_SIZE):
                size_bytes += len(chunk)
                if size_bytes > MAX_RECEIPT_BYTES:
                    raise HTTPException(413, "The receipt exceeds 10 MiB.")
                saved_file.write(chunk)

            if size_bytes == 0:
                raise HTTPException(400, "The uploaded receipt is empty.")

            # Validate actual file magic bytes / dimensions via packages/documents/formats.py
            try:
                validate_receipt(file.file)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception:
            # Clean up partial/invalid file before re-raising
            saved_file.close()
            receipt_path.unlink()
            raise

    return {
        "receipt_id": receipt_id,
        "filename": file.filename,
        "size_bytes": size_bytes,
    }


# Path validator ensuring receipt_id is a valid UUID (with or without dashes)
ReceiptId = Annotated[
    str,
    PathParameter(
        pattern=r"^(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})$",
        description="Paste the receipt_id from the upload response without quotation marks.",
    ),
]


# Direct extraction endpoint (used via API/Swagger): reads saved file and returns page-by-page OCR fields
@app.post("/receipts/{receipt_id}/extract")
def extract_receipt(receipt_id: ReceiptId, _: AuthenticatedUser = Depends(get_current_user)) -> list[PageReceipt]:
    return read_saved_receipt(receipt_id)


# Manual-mode endpoint (called from review.js form): extracts receipt fields and compares total vs claimed amount
@app.post("/receipts/{receipt_id}/review")
def review_uploaded_receipt(
    receipt_id: ReceiptId,
    claim: ClaimDetails,
    _: AuthenticatedUser = Depends(get_current_user),
) -> ReceiptReview:
    return review_receipt(read_saved_receipt(receipt_id), claim)


# Reads a saved receipt from ./receipts/<hex> and runs AI vision extraction.
# Called by: /receipts/{id}/extract, /receipts/{id}/review, /claims/drafts/{id}/receipt, and agent_turn.py (on first attach).
# Flow: Try Groq vision first (if GROQ_API_KEY is set) -> if unavailable, fall back to Gemini vision.
# For PDFs, delegates to packages/documents/voucher.py:extract_voucher_fields() for page-by-page reading.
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
                    # Groq failed or rate-limited -> rewind file stream and fall back to Gemini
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


# Global FastAPI exception handlers: turn domain/infra errors into clean HTTP status codes for the frontend
@app.exception_handler(DatabaseUnavailable)
async def database_unavailable(_: Request, error: DatabaseUnavailable) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(error)})


@app.exception_handler(VisionUnavailable)
async def vision_unavailable(_: Request, error: VisionUnavailable) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(error)})


@app.exception_handler(DraftConflict)
async def draft_conflict(_: Request, error: DraftConflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(error)})


# Security guard: ensures only the draft's owner (or a super_admin) can read or modify a draft
def _assert_draft_access(draft: DraftResponse, user: AuthenticatedUser) -> DraftResponse:
    owner_id = getattr(draft, "user_id", None)
    if owner_id is not None and owner_id != user.user_id and user.role_name != "super_admin":
        raise HTTPException(403, "You do not have access to this claim draft.")
    return draft


# Security guard: ensures the user is allowed to submit/check claims for the requested branch_id
def _assert_branch_access(branch_id: int | None, user: AuthenticatedUser) -> None:
    if branch_id is not None and not user.can_access_branch(branch_id):
        raise HTTPException(403, "You do not have access to the selected branch.")


# Filters the full branch dropdown list down to only the branches this user is allowed to access
def _scope_options_for_user(options: PolicyOptions, user: AuthenticatedUser) -> PolicyOptions:
    if user.branch_scope == "all":
        return options
    return PolicyOptions(
        expenses=options.expenses,
        branches=[PolicyOption(id=b.id, name=b.name) for b in user.branches],
    )


# Called by sidebar in review.js on page load to list recent drafts belonging to the logged-in user
@app.get("/claims/drafts")
def list_my_drafts(user: AuthenticatedUser = Depends(get_current_user)) -> list[dict]:
    return list_user_drafts(user.user_id)


@app.post("/agent/turn/stream")  # Register this function for POST /agent/turn/stream
<<<<<<< Updated upstream
async def unified_agent_turn(  # Async endpoint that runs one chat turn with the agent
=======
async def unified_agent_turn(  # Async endpoint that runs one chat turn with the agent (called by review.js:streamUnifiedTurn)
>>>>>>> Stashed changes
    body: AgentTurnRequest,  # Request body: message, draft_id, receipt_id, revision, history
    user: AuthenticatedUser = Depends(get_current_user),  # The logged-in user (rejects the request if not logged in)
) -> StreamingResponse:  # Returns a response that is sent piece by piece
    async def events():  # Generator that produces the stream, one line per event
        try:  # Catch errors and send them as events
<<<<<<< Updated upstream
            async for event in stream_agent_turn(body, user):  # Run the agent and receive its events
=======
            async for event in stream_agent_turn(body, user):  # Run the agent (apps/api/agent_turn.py) and receive its events
>>>>>>> Stashed changes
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
<<<<<<< Updated upstream
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},  # Ask for no caching and no proxy buffering, so events can arrive immediately
=======
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},  # Ask for no caching and no proxy buffering, so events arrive immediately
>>>>>>> Stashed changes
    )  # End of response


# Loads a single draft by UUID (used by browser when reopening a session or refreshing)
@app.get("/claims/drafts/{draft_id}")
def load_claim_draft(draft_id: UUID, user: AuthenticatedUser = Depends(get_current_user)) -> DraftResponse:
    draft = get_draft(draft_id)
    if draft is None:
        raise HTTPException(404, "Claim draft not found.")
    return _assert_draft_access(draft, user)


# Fetches active expense types & branches from MCP (apps/mcp/server.py), filtered to this user's branch scope
@app.get("/claims/policy-options")
async def get_policy_options(user: AuthenticatedUser = Depends(get_current_user)) -> PolicyOptions:
    try:
        options = await policy_options()
        return _scope_options_for_user(options, user)
    except PolicyUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc


# Runs deterministic policy/budget/duplicate checks (apps/api/policy_review.py) for a draft;
# guards against concurrent edits by verifying revision did not change mid-check.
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


# Payload sent by policy.js when the user clicks "Confirm draft" checkpoint button
class ConfirmReviewInput(PolicyInput):
    confirmation: Literal["Confirm draft"]
    reviewed_budget: str


# Human checkpoint #1 (Review confirmation):
# Re-runs policy check to ensure budget status didn't drift, then saves confirmation into DB (claim_drafts.py)
# so the UI unlocks the next checkpoint ("Approve creation").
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


# Reads saved policy thread state + chat messages for this draft (from expense_claim_policy_threads table)
@app.get("/claims/drafts/{draft_id}/thread")
def get_claim_thread(draft_id: UUID, user: AuthenticatedUser = Depends(get_current_user)):
    _assert_draft_access(load_claim_draft(draft_id, user), user)
    return read_thread(draft_id)


# Saves UI policy thread state / messages (used by policy.js)
@app.post("/claims/drafts/{draft_id}/thread")
def save_claim_thread(draft_id: UUID, body: ThreadUpdate, user: AuthenticatedUser = Depends(get_current_user)):
    _assert_draft_access(load_claim_draft(draft_id, user), user)
    save_thread(draft_id, body)
    return {"saved": True}


class RejectDraftInput(BaseModel):
    revision: int
    stage: Literal["review", "creation"]


# Called when user clicks "Reject" at either review stage or creation stage; records decision on the draft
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


# Human checkpoint #2 (Final claim creation):
# Called from policy.js:creationReply() when user clicks "Approve creation" or replies with a line item.
# Flow: Validates draft confirmation -> claim_threads.py:prepare_creation() -> MCP create_claim -> Opera Backend (:8001/claims).
@app.post("/claims/drafts/{draft_id}/prepare-creation")  # Register this function for POST /claims/drafts/{draft_id}/prepare-creation
async def prepare_claim_creation(  # Async endpoint for final claim creation
    draft_id: UUID,  # Draft ID from the URL path
    body: CreationReply,  # Request JSON: revision, decision ("approve"), and optional line-item message
    user: AuthenticatedUser = Depends(get_current_user),  # Logged-in user from cookie (rejects with 401 if not signed in)
):
    draft = _assert_draft_access(await run_in_threadpool(load_claim_draft, draft_id, user), user)  # Load draft in worker thread & verify this user owns it (or is super_admin)
    if draft.revision != body.revision or not draft.messages[-1].content.startswith("Draft review confirmed for INR "):  # Reject if draft changed OR Checkpoint #1 ("Confirm draft") wasn't completed yet
        raise DraftConflict("Confirm the current draft before preparing claim creation.")  # Returns HTTP 409 so browser reloads the latest draft
    pause_flow("creation_approval")  # Optional pdb debugger stop if EXPENSE_DEBUG_FLOW includes "creation_approval"
    message = await prepare_creation(draft, body.message, user=user)  # Run claim_threads.py:prepare_creation() -> re-checks policy, resolves line item, calls MCP create_claim
    threads = await run_in_threadpool(read_thread, draft_id)  # Re-read saved thread rows from DB to see what prepare_creation() recorded
    state = next((row["state"] for row in threads if row["revision"] == body.revision), {})  # Find the state JSON for this draft revision
    return {"message": message, "created": bool((state.get("creation") or {}).get("claim_id"))}  # Return reply text + created=True/False back to policy.js:creationReply()


class ExceptionDecisionInput(BaseModel):
    revision: int
    decision: Literal["approve_exception", "request_employee_fix", "reject"]
    note: EmployeeMessage | None = None


# Records human reviewer decision when a claim was escalated (budget exception or prompt injection)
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


# Streams the original uploaded receipt file back to the browser preview pane (review.js)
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


# Replaces the receipt file on an existing draft, re-extracts OCR fields, and bumps draft revision via claim_drafts.py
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
