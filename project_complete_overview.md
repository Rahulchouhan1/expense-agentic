# Expense Claim Agent: complete overview

State of the project on 10 December 2026.

**Contents**

1. [What it does](#1-what-it-does)
2. [Architecture](#2-architecture)
3. [Folder and file map](#3-folder-and-file-map)
4. [End-to-end workflow](#4-end-to-end-workflow)
5. [Business rules](#5-business-rules)
6. [The agent](#6-the-agent)
7. [AI usage](#7-ai-usage)
8. [MCP tools](#8-mcp-tools)
9. [Web addresses (API)](#9-web-addresses-api)
10. [The web page](#10-the-web-page)
11. [Database](#11-database)
12. [Setup and running](#12-setup-and-running)
13. [Settings](#13-settings)
14. [Testing](#14-testing)
15. [Debugging and logs](#15-debugging-and-logs)
16. [Safety measures](#16-safety-measures)
17. [Known problems](#17-known-problems)
18. [Not built yet](#18-not-built-yet)
19. [How to learn the code](#19-how-to-learn-the-code)
20. [Word list](#20-word-list)

---

## 1. What it does

An employee uploads a receipt and types something like "Raise a stationery expense for INR 1850". The app reads the receipt, checks the claim against company rules, asks for anything missing and, after approval, creates the claim in the Opera expense database.

The main design idea:

> **AI reads and suggests. Normal code decides. A human approves.**

---

## 2. Architecture

```text
 Browser (apps/web)
    |
    v
 Main app :8000 ---------> AI provider (Gemini or Groq)
 (apps/api/main.py)
    |        |
    |        +-----------> Database: drafts, chat, approvals, agent log
    v
 MCP tool server (apps/mcp, started automatically by the main app)
    |  read tools -------> Database: policy, budget, existing claims
    |  write tools
    v
 Claim backend :8001 ----> Database: real claim records
 (apps/api/opera_app.py)
```

| Program | Job | Start it yourself? |
|---|---|---|
| Main app, port 8000 | Web page, drafts, checks, agent | Yes |
| Claim backend, port 8001 | Creates, submits and updates real claims | Yes, to create claims |
| MCP server | The fixed set of tools | No, with the default `stdio` setting |
| PostgreSQL | Stores everything | Yes |

**Why two web programs?** Preparing a claim and writing company records are separate jobs. The main app never writes the Opera claim tables directly. It asks the claim backend, through an MCP tool.

**Technology:** Python, FastAPI, Pydantic, PostgreSQL (psycopg for drafts, SQLAlchemy for Opera tables), the MCP Python SDK, Gemini or Groq, plain HTML, CSS and JavaScript.

---

## 3. Folder and file map

### Main app and claim backend: `apps/api`

| File | What it does |
|---|---|
| [main.py](apps/api/main.py) | All web addresses of the main app |
| [claim_drafts.py](apps/api/claim_drafts.py) | Create, update and confirm drafts; the amount check |
| [receipt_review.py](apps/api/receipt_review.py) | Reads the total text and compares it with the claim |
| [policy_review.py](apps/api/policy_review.py) | Age, vendor, duplicate and budget checks |
| [policy_resolution.py](apps/api/policy_resolution.py) | Finds expense type, branch and date |
| [policy_agent.py](apps/api/policy_agent.py) | Chooses the next step: look up, check or ask |
| [claim_threads.py](apps/api/claim_threads.py) | Saved policy conversation and claim creation |
| [database.py](apps/api/database.py) | Connection for draft tables |
| [db.py](apps/api/db.py) | Connection for Opera tables |
| [config.py](apps/api/config.py) | Settings from `.env` |
| [flow_debug.py](apps/api/flow_debug.py) | Optional debugger pauses |
| [opera_app.py](apps/api/opera_app.py) | Entry point of the claim backend |
| [routes/claims.py](apps/api/routes/claims.py) | Claim backend addresses |
| [services/claim_service.py](apps/api/services/claim_service.py) | Create, submit and update logic |
| [repositories/claims_repo.py](apps/api/repositories/claims_repo.py) | SQL for claims |
| [repositories/policy_repo.py](apps/api/repositories/policy_repo.py) | Budget, approver, status and fiscal year |
| [schemas/claims.py](apps/api/schemas/claims.py) | Shape of claim requests and replies |
| [migrations/](apps/api/migrations/) | SQL that creates the app's own tables |

### Agent: `apps/worker`

| File | What it does |
|---|---|
| [agent_runner.py](apps/worker/agent_runner.py) | Plans and runs the investigation |
| [mcp_client.py](apps/worker/mcp_client.py) | Talks to the MCP server |
| [state.py](apps/worker/state.py) | Shape of the agent's plan and result |
| [config.py](apps/worker/config.py) | How to reach the MCP server |

### Tools: `apps/mcp`

| File | What it does |
|---|---|
| [server.py](apps/mcp/server.py) | Declares the tools |
| [db_queries.py](apps/mcp/db_queries.py) | Read-only SQL |
| [api_tools.py](apps/mcp/api_tools.py) | Calls the claim backend |
| [config.py](apps/mcp/config.py) | Read-only database session |
| [schemas.py](apps/mcp/schemas.py) | Shape of tool results |
| [observability.py](apps/mcp/observability.py) | Tool audit log |

`apps/mcp_server` holds only an early [plan for the tools](apps/mcp_server/README.md). The real server is `apps/mcp`.

### Shared code: `packages`

| File | What it does |
|---|---|
| [domain/rules.py](packages/domain/rules.py) | Core rules, with no database, AI or network |
| [documents/formats.py](packages/documents/formats.py) | Checks file type and image size |
| [documents/pdf.py](packages/documents/pdf.py) | Checks PDFs and extracts text |
| [documents/voucher.py](packages/documents/voucher.py) | Reads receipt fields, page by page |
| [documents/reflection.py](packages/documents/reflection.py) | Checks extracted values against text |
| [documents/triage.py](packages/documents/triage.py) | Spots suspicious instructions; file fingerprints |
| [llm/gemini_receipts.py](packages/llm/gemini_receipts.py) | Gemini receipt reading |
| [llm/groq_receipts.py](packages/llm/groq_receipts.py) | Groq receipt reading |
| [llm/claim_messages.py](packages/llm/claim_messages.py) | Turns your message into fields |
| [llm/claim_text.py](packages/llm/claim_text.py) | One entry point for AI text questions |
| [llm/tool_agent.py](packages/llm/tool_agent.py) | Lets the AI call tools, within limits |

### Everything else

| Path | What it holds |
|---|---|
| [apps/web/static/](apps/web/static/) | `index.html`, `review.js`, `policy.js`, `styles.css` |
| [tests/](tests/) | Automated tests |
| [evals/](evals/) | Empty for now; evals are being rebuilt |
| [infra/](infra/) | Only a note; no deployment code yet |
| [compose.yaml](compose.yaml) | Optional local PostgreSQL |
| [.github/workflows/check.yml](.github/workflows/check.yml) | Runs tests on every push and pull request |

---

## 4. End-to-end workflow

```text
upload -> read receipt -> read message -> amount check -> draft saved
   -> find expense type, branch, date -> policy checks
   -> Confirm draft -> Approve creation -> claim created
```

### Step 1: Upload

[`receive_receipt`](apps/api/main.py#L78) saves the file in `receipts/` under a random ID.

- Accepts PDF, PNG or JPEG, decided by the file's content, not its name
- Maximum 10 MiB; images up to 25 megapixels; no animated images
- Encrypted or empty PDFs are rejected

### Step 2: Read the receipt

[`read_saved_receipt`](apps/api/main.py#L131) uses Groq if `GROQ_API_KEY` is set, otherwise Gemini.

- **PDF:** each page is read twice, by plain code from the text layer and by AI. Plain code wins where both found a field. Up to 4 pages are read at once.
- **Image:** AI only.

Fields: total, vendor, receipt date, reference number, employee name, payee name, description and any extra facts. Each has **evidence** (the quoted text) and a page number.

```json
"total": { "total_as_written": "INR 1,850.00", "evidence": "Total: INR 1,850.00" }
```

### Step 3: Read your message

[`interpret_claim_message`](packages/llm/claim_messages.py#L27) returns only amount, category and description. A bare number in reply to an amount question is read without AI.

### Step 4: Amount check and draft

[`evaluate`](apps/api/claim_drafts.py#L56) decides the draft status:

| Status | Meaning |
|---|---|
| `awaiting_details` | No claim amount yet |
| `needs_review` | Receipt total unclear, foreign currency, or pages disagree |
| `needs_correction` | Your amount differs from the receipt |
| `ready_for_policy` | Amounts match |

- Money is stored as whole **paise**, to avoid rounding errors.
- One receipt has at most one draft.
- Every change raises the **revision**. A request using an old revision is refused.
- You can replace the receipt on a draft; the old receipt ID is recorded.

### Step 5: Find expense type, branch and date

On a draft's first `ready_for_policy` view, the page runs the [agent](#6-the-agent). Later replies use [`resolve_draft_policy`](apps/api/main.py#L271). If the agent run fails, the page falls back to it too.

- The expense type needs a clue from you; the receipt alone isn't enough.
- A merchant's address is never used as your branch.
- Each AI match must quote text that really exists in the evidence.
- An ambiguous date such as 03/04 is not guessed; you are asked.

Your answers are saved with the draft revision.

### Step 6: Policy checks

[`check_policy`](apps/api/policy_review.py#L79) runs in this order: bill age and amount, vendor, duplicate, budget. See [business rules](#5-business-rules).

| Result | Meaning |
|---|---|
| `passed` | All checks passed |
| `needs_correction` | Something must be fixed |
| `pending` | A check couldn't run |
| `escalated` | Duplicate or over budget; a person should look |

### Step 7: Two approvals

1. **Confirm draft** re-runs the checks. If the budget message changed, you must review again.
2. **Approve creation** runs them once more, asks AI for the line item description, and asks you if it can't find one.

**Reject review** or **Reject creation** records the decision and keeps the draft.

### Step 8: Claim creation

[`create_reviewed_claim`](apps/api/claim_threads.py#L179) first records the attempt, so a double click can't create two claims. It then calls the `create_claim` tool.

The [claim backend](apps/api/services/claim_service.py#L34):

1. Validates age, amounts, line items and required documents
2. Refuses an exact duplicate (HTTP 409)
3. Checks the budget and picks the next approver role
4. Saves claim, line items, attachments and history in one transaction

The claim number looks like `EXP-2026-12-000123`. The status is `needs_fix` if anything was found, otherwise `draft`.

If the backend isn't running, the draft stays saved and you can retry by replying.

### Step 9: Submit

The claim backend can move a `draft` claim to `submitted`. **The web page never does this**, and there is no approval screen.

---

## 5. Business rules

| Rule | Detail | Where |
|---|---|---|
| Bill age | 0 to 45 days old | [rules.py](packages/domain/rules.py) |
| Amount | Positive, and equal to the receipt total | [rules.py](packages/domain/rules.py) |
| Line items | At least one; each positive; sum equals bill amount | [rules.py](packages/domain/rules.py) |
| Required documents | `voucher`, `conveyance_statement`, `expense_summary` | [rules.py](packages/domain/rules.py) |
| Vendor | Needed if the expense type says so | [policy_review.py](apps/api/policy_review.py) |
| Exact duplicate | Same branch, bill number and bill date | [db_queries.py](apps/mcp/db_queries.py) |
| Near duplicate | Same branch, date and amount | [db_queries.py](apps/mcp/db_queries.py) |
| Budget | Claim must not exceed what remains (allocated minus used) | [policy_review.py](apps/api/policy_review.py) |
| Budget period | A monthly budget is preferred over a yearly one | [db_queries.py](apps/mcp/db_queries.py) |
| Fiscal year | April to March, for example `2026-2027` | [policy_repo.py](apps/api/repositories/policy_repo.py) |

---

## 6. The agent

[`stream_run`](apps/worker/agent_runner.py#L202) sends its progress to the page as it works.

1. **Scan** receipt evidence and your messages for instructions such as "ignore the rules" or "approve this". If found, stop and ask for human review.
2. **Stop early** if the receipt is unreadable or the amount isn't settled.
3. **Plan** the steps for this claim.
4. **Investigate:** the AI may use only these read tools, for at most 8 rounds: `get_expense_policy_options`, `get_expense_policy`, `check_duplicate`, `get_claim_details`.
5. **Fall back** to a simpler matcher if the AI fails.
6. **Gate:** normal code runs the policy checks. The AI doesn't decide this.
7. **Summarise** for an approver.
8. **Log** the run in the database, with each step linked to the previous one by a hash.

The agent can't create or change claims.

**Currently broken with Gemini:** step 4 fails before the AI is contacted, because Gemini rejects part of a tool's description. The page silently falls back to `resolve-policy`, where normal code calls the tools. See [known problems](#17-known-problems).

---

## 7. AI usage

| Task | Input sent to the provider |
|---|---|
| Read receipt | The receipt page or image |
| Read message | Your message and the last question |
| Match catalog | Evidence text, expense types and branch names |
| Choose next step | Category, recent messages, missing fields |
| Agent investigation | Draft details and tool results |
| Interpret a budget question | Message, history, claim inputs |
| Write line item | Draft, receipt fields and conversation |

| Provider | Used when | Default model |
|---|---|---|
| Groq | `GROQ_API_KEY` is set | `qwen/qwen3.8-27b` |
| Gemini | Otherwise | `gemini-3.1-flash-lite` |

Groq needs Poppler (`pdftoppm`) to read PDFs.

**Data warning:** with real company data in the database, branch names, expense types and claim details can leave your machine. Get approval first, and use made-up receipts.

---

## 8. MCP tools

| Tool | Type | What it does |
|---|---|---|
| `get_expense_policy_options` | Read | Lists expense types and active branches |
| `get_expense_policy` | Read | Policy, budget and approval levels |
| `check_duplicate` | Read | Looks for matching claims |
| `get_claim_details` | Read | One claim with items and attachments |
| `get_claim_status` | Backend | Current status and next approver |
| `create_claim` | Backend write | Creates a claim |
| `submit_claim` | Backend write | Submits a draft claim |
| `update_claim` | Backend write | Edits a `draft` or `needs_fix` claim |

Also one resource (`expense://policy/rules`) and one prompt (`triage_expense_claim`).

Read tools use a read-only database session. Setting `MCP_AUTHORIZED_CLAIM_ID` limits `get_claim_details` to one claim. Only safe requests are retried; creating a claim is sent once.

---

## 9. Web addresses (API)

Try them at `http://127.0.0.1:8000/docs` and `http://127.0.0.1:8001/docs`.

### Main app, port 8000

| Method and path | Purpose |
|---|---|
| `GET /` | Web page |
| `POST /claims/preview` | Offline rule check |
| `POST /receipts` | Upload a file |
| `POST /receipts/{id}/extract` | Read its fields |
| `POST /receipts/{id}/review` | Read and compare an amount (manual mode) |
| `POST /claims/drafts` and `/claims/drafts/stream` | Start a draft |
| `GET /claims/drafts/{id}` | Load a draft |
| `POST /claims/drafts/{id}/messages` and `/messages/stream` | Reply |
| `GET`, `POST /claims/drafts/{id}/receipt` | View or replace the receipt |
| `GET /claims/policy-options` | Expense types and branches |
| `POST /claims/resolve-expense-type` | Match a typed expense type |
| `POST /claims/drafts/{id}/agent-run/stream` | Run the agent |
| `POST /claims/drafts/{id}/resolve-policy` | Find missing details and check |
| `POST /claims/drafts/{id}/policy-check` | Check with given details |
| `GET`, `POST /claims/drafts/{id}/thread` | Policy conversation |
| `POST /claims/drafts/{id}/route-policy-reply` | Handle "check the budget again" |
| `POST /claims/drafts/{id}/confirm-review` | Confirm draft |
| `POST /claims/drafts/{id}/reject` | Reject |
| `POST /claims/drafts/{id}/exception-decision` | Reviewer decision |
| `POST /claims/drafts/{id}/prepare-creation` | Create the claim |

### Claim backend, port 8001

| Method and path | Purpose |
|---|---|
| `GET /health` | Is it running? |
| `POST /claims/preview` | Offline rule check |
| `POST /claims` | Create |
| `GET /claims/{id}/status` | Status |
| `POST /claims/{id}/submit` | Submit |
| `PATCH /claims/{id}` | Update |

---

## 10. The web page

- **Agent workspace:** chat, receipt attach or drag and drop, quick-choice buttons and approval buttons
- **Manual mode** ("Enter details manually"): type an amount and compare it with a receipt, without a draft
- **Inspector:** tabs for extracted fields, the original receipt, and checks
- **Sidebar:** recent claims, kept in your browser (up to 12)
- **Light and dark theme**

[review.js](apps/web/static/review.js) handles upload, drafts and display. [policy.js](apps/web/static/policy.js) handles policy questions and approvals.

---

## 11. Database

### Tables the app creates

| Table | Holds | Migration |
|---|---|---|
| `expense_claim_drafts` | Drafts and extracted receipt fields | 001 |
| `expense_claim_draft_messages` | Chat | 001 |
| `expense_claim_policy_threads` | Policy answers, approvals, creation result | 002 |
| `expense_claim_receipt_versions` | Replaced receipts | 003 |
| `expense_agent_runs` | Agent runs | 004 |
| `expense_agent_steps` | Agent step log | 004 |
| `expense_receipt_fingerprints` | Not used by any code yet | 004 |

### Existing Opera tables the app needs

The repository does **not** include their schema.

| Table or view | Use |
|---|---|
| `expense_master` | Expense types and their rules |
| `expense_budgets` | Budgets |
| `expense_approval_workflow` | Approval levels |
| `opera_branch` | Branches |
| `opera_expense_claim` | Claims |
| `opera_expense_claim_line_items` | Claim items |
| `opera_expense_claim_attachments` | Claim documents |
| `opera_expense_claim_history` | Claim audit trail |
| `vw_expense_next_action` | Next approver |

Receipt files are stored on disk in `receipts/`, not in the database.

---

## 12. Setup and running

Needs Python 3.10 or newer, PostgreSQL with the Opera schema, and a Gemini or Groq key.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env      # then edit it; skip if .env already exists
```

Run **all four** migrations in order. For the local Podman database:

```sh
cat apps/api/migrations/00*.sql | podman exec -i opera-expense-db psql -U postgres -d opera_expense_copy -v ON_ERROR_STOP=1
```

Start each program in its own terminal:

```sh
.venv/bin/python -m uvicorn apps.api.main:app --port 8000
.venv/bin/python -m uvicorn apps.api.opera_app:app --port 8001
```

Open http://127.0.0.1:8000.

**This machine:** the database is the Podman container `opera-expense-db`, on `127.0.0.1:5433`, database `opera_expense_copy`. It isn't the one in `compose.yaml`.

```sh
podman start opera-expense-db
podman exec -it opera-expense-db psql -U postgres -d opera_expense_copy
```

---

## 13. Settings

Put these in `.env`. Git ignores it. Never commit it.

| Setting | Purpose |
|---|---|
| `DATABASE_URL` | PostgreSQL address |
| `DB_DRIVER`, `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | Separate database settings for Opera tables |
| `GEMINI_API_KEY`, `GEMINI_MODEL` | Gemini |
| `GROQ_API_KEY`, `GROQ_MODEL` | Groq |
| `APP_ENV` | Claim creation from chat works only with `development` (the default) |
| `CLAIM_TEST_CREATOR`, `CLAIM_TEST_CREATOR_ROLE` | Name recorded on claims; set your own test value |
| `EXPENSE_API_BASE_URL`, `EXPENSE_API_TIMEOUT_SECONDS` | Where the claim backend is |
| `MCP_TRANSPORT` | `stdio` (default) or `streamable-http` (currently broken) |
| `MCP_SERVER_COMMAND`, `MCP_SERVER_ARGS`, `MCP_SERVER_URL`, `MCP_CLIENT_TIMEOUT_SECONDS`, `MCP_SERVER_NAME` | MCP connection |
| `MCP_AUTHORIZED_CLAIM_ID` | Limit claim reading to one claim |
| `EXPENSE_DEBUG_FLOW`, `EXPENSE_DEBUG_AMOUNT_CHECK` | Debugger pauses |

`ANTHROPIC_API_KEY`, `AWS_PROFILE`, `AWS_REGION` and `S3_BUCKET` appear in `.env.example` but nothing uses them yet.

---

## 14. Testing

### Automated

```sh
.venv/bin/python -m unittest discover -s tests -v    # 38 tests
```

They passed on 10 December 2026. They don't call a real AI or database.

| Test file | Covers |
|---|---|
| `test_preview.py` | 45-day limit, amounts |
| `test_budget_review.py` | Budget limits |
| `test_claims_api.py` | Claim backend |
| `test_policy_resolution.py` | Matching and confirmation |
| `test_agentic_pipeline.py` | Agent, injection, tool limits |
| `test_mcp_client.py`, `test_mcp_api_tools.py`, `test_mcp_db_tools.py` | MCP |

The earlier evals were removed so they can be rebuilt.

### By hand

Use **made-up** receipts. Test PDFs are in `local-data/test-receipts/` on this machine (not in Git, and their dates age).

| Test | Expected |
|---|---|
| Matching amount | Checks, then **Confirm draft** |
| Wrong amount | Asks you to correct it |
| Bill older than 45 days | Rejected for its date |
| Amount above remaining budget | Budget exception required |
| Same bill after a claim exists | Duplicate warning |

Tried by hand so far: reading a PDF receipt, the amount check, and one claim through to creation (it saved as `needs_fix`). The other rows describe what the code should do.

---

## 15. Debugging and logs

**Pause at chosen points** (run in a terminal, without `--reload`; type `c` to continue):

```sh
EXPENSE_DEBUG_FLOW=upload,receipt_read,amount_check,policy_result .venv/bin/python -m uvicorn apps.api.main:app --port 8000
```

Other points: `draft_start`, `message_read`, `draft_reply`, `policy_inputs`, `review_confirmation`, `reject`, `creation_approval`, `before_mcp_create`, `mcp_create_result`, `backend_before_save`, `backend_saved`. Use `all` for every one.

Add `?debug=1` to the page address to pause in the browser.

**Logs:** requests appear in each program's terminal. MCP tool calls are written as one JSON line each.

**Common messages**

| Message | Meaning |
|---|---|
| "The receipt total is unclear" | No usable total was read; try a PDF with real text |
| "Gemini could not return a valid receipt result" | Gemini failed; retry. The real reason isn't logged |
| "I couldn't reach the Expense Backend" | Start the program on port 8001 |
| "The claim database is unavailable" | Check the container and `DATABASE_URL` |
| "The draft changed" | Reload the page |

---

## 16. Safety measures

- AI is told to treat receipts and messages as data, not instructions
- A scan flags common injection phrases
- The agent has read tools only
- Money, date and budget decisions are plain code
- Revisions stop old screens overwriting newer data
- Creation attempts are recorded before sending
- Claim creation is never retried automatically
- Uploads are limited by type and size
- The page inserts text safely, not as HTML

**These do not replace a login.** There is none. Keep the app on your own machine.

---

## 17. Known problems

Found by reading the code on 10 December 2026. "Seen" means it also happened when run.

### Fix first

| # | Problem | Effect |
|---|---|---|
| 1 | Chat attaches only the bill, but three other documents are required | Chat claims save as `needs_fix` and can't be submitted, because updating never changes status. **Seen** (the `needs_fix` part) |
| 2 | The thread address stores any keys the browser sends, including `attachments` | Someone can fake the required documents |
| 3 | An `escalated` near duplicate doesn't block confirmation | The employee carries on without a reviewer |
| 4 | No login or permissions | Anyone with access can approve or submit as anyone |
| 5 | MCP client checks `isError`, but the library uses `is_error` | Tool errors look like success. **Seen** |
| 6 | HTTP transport expects 3 values; the library returns 2 | `streamable-http` fails. **Seen** |
| 7 | Gemini omits the total on image receipts | Image claims get stuck. **Seen** with made-up images |
| 8 | Gemini rejects `exclusiveMinimum` in the tool descriptions ([tool_agent.py](packages/llm/tool_agent.py)) | With Gemini, the agent never lets the AI call a tool. **Seen** |

### Should fix

| Problem | Effect |
|---|---|
| "Please approve this claim" counts as injection | False alarm. **Seen** in the detector |
| An old bill triggers a vendor question | Confusing |
| The agent checks values against their own quotes | It reports "verified" without independent proof |
| No database lock on duplicate check or submit | Simultaneous requests can double up |
| Blocking calls inside async code | Other requests wait |
| A real-looking email is the default claim creator | Claims carry that name |
| Agent errors are sent to the browser as raw text | May reveal internal details |
| Gemini failures aren't logged | Hard to diagnose |
| README mentions only the first migration | Setup confusion |

---

## 18. Not built yet

- Login and roles
- Uploading the three supporting documents
- Submit button and approval screens
- Notifications
- Cloud file storage (S3)
- Deployment setup
- Duplicate detection by file fingerprint (code and table exist but aren't connected)
- OCR cross-check with retry (written, not connected)
- Evals (to be rebuilt, scoring a real AI model)

---

## 19. How to learn the code

Read in this order:

1. [rules.py](packages/domain/rules.py)
2. [claim_drafts.py](apps/api/claim_drafts.py)
3. [policy_review.py](apps/api/policy_review.py)
4. [main.py](apps/api/main.py)
5. [claim_threads.py](apps/api/claim_threads.py)
6. [server.py](apps/mcp/server.py)
7. [claim_service.py](apps/api/services/claim_service.py)
8. [agent_runner.py](apps/worker/agent_runner.py)

Then check yourself:

- Why is money stored in paise?
- Which decisions does AI never make?
- Why does the backend check again after the main app already did?
- What stops a double click creating two claims?
- Why did your first chat claim end as `needs_fix`?

---

## 20. Word list

| Word | Meaning |
|---|---|
| Draft | A claim being prepared; not yet in company records |
| Claim | A record in the Opera tables |
| Revision | Version number of a draft |
| Paise | 1/100 of a rupee |
| Evidence | The receipt text a value came from |
| MCP | A standard way to offer a fixed set of tools to a program or AI |
| Agent | AI that picks which tools to use, within limits |
| Prompt injection | Text that tries to give the AI orders |
| Migration | SQL that creates or changes tables |
| Escalation | Sending a case to a person |
