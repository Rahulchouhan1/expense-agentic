# Expense Claim Agent

A Python starter for the separate expense application described in the design.

## First run

From the repository root with Python 3.10 or newer:

```sh
python -m unittest discover -s tests -v
```

The preview checks dates, positive amounts, amount agreement and required documents. A successful preview leaves the claim unsubmitted. OCR, duplicate and budget checks, durable workflow state and human routing are implementation tasks.

## Optional API

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m uvicorn apps.api.main:app
```

On macOS or Linux use `.venv/bin/python`. Open [interactive API docs](http://127.0.0.1:8000/docs), choose POST /claims/preview, and enter today's bill date, integer amounts in paise and the document names `voucher`, `conveyance_statement`, `expense_summary`.

## Database and AWS

Copy `.env.example` to `.env`, set a development-only POSTGRES_PASSWORD, then run `docker compose up -d --wait db`. Connect on localhost:5432 using the database and user in the example. Stop with `docker compose stop db`. This starts an empty persistent development database.

The preview runs offline. For the future hosted database adapter, set DATABASE_URL locally. For the storage adapter, use an AWS profile locally or an IAM role in deployment, plus AWS_REGION and S3_BUCKET. The app reads DATABASE_URL for conversational drafts and GEMINI_API_KEY for receipt extraction and message parsing. Use synthetic receipts in Git.

## First pull requests

| Owner | Paths | First deliverable and acceptance check |
| --- | --- | --- |
| Backend and database | apps/api, packages/domain, tests | Add versioned migrations for claims, evidence, budgets and workflow steps. Persist a draft and demonstrate that two submissions with one idempotency key produce one transition. |
| Agent and MCP | apps/worker, apps/mcp_server, packages/llm, evals | Implement the three scoped reads in the [tool contract](apps/mcp_server/README.md) with fixture adapters. Run a worker-to-server call and test refusal for a different claim. |
| AWS and document intake | packages/documents, apps/web | Add a storage interface with local and S3 implementations. Upload one synthetic two-page receipt, extract page-linked evidence, and return a correction request for unreadable input. |

With two developers, combine agent and document intake under one owner and assign the upload endpoint to the backend owner. Open a branch per deliverable and include its acceptance test in the pull request. Integrate on one synthetic claim before adding employee screens, Keycloak roles, approver summaries and notifications.

## Repository layout

| Path | What belongs here |
| --- | --- |
| apps/api, apps/web | Claim API and employee screens. The backend owns schema migrations under apps/api/migrations when persistence lands. |
| apps/worker, apps/mcp_server | Workflow orchestration and the scoped tool server. Keep tool contracts alongside the server. |
| packages/domain | Deterministic claim rules shared by the API and worker. This package can run without a database, model or network. |
| packages/documents, packages/llm | Document evidence extraction and model access. Provider-specific code lives with the feature that uses it. |
| tests | Automated software checks, including the 45-day boundary and amount mismatch. |
| evals | Labelled receipt scenarios and expected agent outcomes for evaluating extraction, evidence and routing quality. |
| infra | Deployment and service provisioning. Root compose.yaml starts the local database. |

Dify separates its web and backend applications, and keeps schema migrations with backend models. We adopt that ownership pattern inside apps/. [Dify backend tree](https://github.com/langgenius/dify/tree/main/api)

OpenAI Agents SDK keeps source, tests, integration tests and runnable examples discoverable separately. We use one tests directory at this scale. [OpenAI Agents SDK tree](https://github.com/openai/openai-agents-python)

Open Deep Research keeps local configuration discoverable with a root .env.example. Its compact root suits a small team. The expense project keeps the same convention and groups its multiple programs under apps/. [Open Deep Research tree](https://github.com/langchain-ai/open_deep_research)

## Expense agent code map

Read these files in order to follow a conversational claim from request to result.

| File | Responsibility |
| --- | --- |
| `apps/api/agent_turn.py` | Load the claim, invoke the model and return the result. |
| `apps/api/agent/state.py` | Typed requests, results and claim session status. |
| `apps/api/agent/prompts.py` | Instructions sent to the model. |
| `apps/api/agent/tools.py` | Available tools and their scoped execution. |
| `apps/api/claim_drafts.py` | Persist draft fields and conversation state. |
| `packages/llm/tool_agent.py` | Bounded model tool loop, provider fallback and traces. |

## MCP and backend responsibilities

The conversational agent gets expense policy, budget, approval workflow and claim details from MCP. `apps/mcp/server.py` is the source of the tool input schemas; the agent discovers its permitted read tools at runtime. `update_claim_draft` and `run_policy_checks` manage the current conversation and its review. Claim creation goes through MCP after the employee confirms the draft.

`packages/domain/rules.py` owns fiscal-year, bill-date, amount and budget rules shared by agent review and the backend. MCP claim operations check the current policy and duplicates before writing an Opera claim, using the same database queries as MCP. `apps/mcp/claim_queries.py` executes the claim SQL. MCP executes claim operations directly using the shared transactional database session.

## Connect to GitHub

Create an empty GitHub repository. From this folder, commit the starter if needed, replace OWNER/REPO below, and push:

```sh
git add .
git commit -m "Set up expense claim agent starter"
git remote add origin https://github.com/OWNER/REPO.git
git push -u origin HEAD:main
```

Teammates can then clone that URL and follow First run.

## Conversational claim drafts

Set DATABASE_URL in the project's private .env to a valid PostgreSQL URI. Run the two CREATE TABLE statements in [001_claim_drafts.sql](apps/api/migrations/001_claim_drafts.sql) manually in that database before using conversational drafts.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Open the local employee screen, attach a synthetic receipt, and type “Raise a travel expense for INR 1850.” The backend reads the message and receipt, stores a draft and its page evidence, and asks for missing information or a correction. Replies update the draft and reuse its saved extraction. The browser restores the current draft after a refresh in the same tab.

The SQL creates tables for drafts and their messages. An amount match puts the draft in the ready-for-policy stage. Policy lookups, submission, and employee authentication are later steps. Use this prototype on localhost with synthetic receipts.

## Employee receipt review

With the API running, open [receipt review](http://127.0.0.1:8000/) to upload a synthetic receipt and compare the original with the extracted fields.

## Extract receipt fields

Upload a synthetic PDF, PNG, or JPEG with POST /receipts, then use its receipt ID with POST /receipts/{receipt_id}/extract in the interactive API docs. The response lists the total, vendor, receipt date, reference number, employee name, payee name, and expense description, with evidence and the original page number. A PDF page with a clear embedded total, vendor, date, and reference number is handled locally. For other pages, the endpoint sends a one-page PDF to Gemini and combines the result with recognizable embedded fields. PNG and JPEG receipts go directly to Gemini as an image and return one result at page 1. Use synthetic vouchers for free-tier development. The Gemini adapter reads GEMINI_API_KEY and the optional GEMINI_MODEL from .env or the environment. Review extracted values before using them in claim checks.

## MCP integration

The teammate MCP server and worker client are included. Follow the
[MCP setup and tool list](apps/mcp/README.md) for the separate Opera-compatible
claim API and test database. The existing receipt and conversational draft
flow continues through the main FastAPI app.

## Groq receipt vision

Set `GROQ_API_KEY` in the project-root `.env` and optionally set `GROQ_MODEL`
(defaults to `qwen/qwen3.8-27b`). With a Groq key, the receipt upload workflow
uses Groq for receipt vision and claim text, including message interpretation,
catalog matching and claim preparation. PDF extraction needs Poppler's
`pdftoppm` on PATH to render individual pages.
Use synthetic receipts when testing the external provider.

## Debug the expense flow locally

Start FastAPI in an interactive terminal without `--reload` or extra workers:

```powershell
$env:EXPENSE_DEBUG_FLOW = "all"
.\.venv\Scripts\python.exe -m uvicorn apps.api.main:app --port 8000
```

Use `c` at each `(Pdb)` prompt to continue. To pause only at a few handoffs,
use a comma-separated list such as `upload,amount_check,policy_result`.
For claim database stops, resume the MCP process before continuing the employee workflow.

Open `http://127.0.0.1:8000/?debug=1` with browser DevTools open to also pause
at browser handoffs. Start with one debugger at a time. The MCP stdio process
continues to use its existing tool logs. Use synthetic data for the walkthrough.
