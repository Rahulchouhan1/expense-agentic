# Expense MCP Layer (`apps/mcp`)

Exposes **8 tools**, **1 policy resource**, and **1 triage prompt**, with structured JSON audit logging to `stderr`:

### Database Tools (Read-Only Postgres `expense_db`)
1. `get_claim_details(claim_id)` — fetches claim header, line items, and attachment keys.
2. `check_duplicate(branch_id, bill_number, bill_date, bill_amount=None)` — checks for duplicate or near-duplicate active claims.
3. `get_expense_policy(expense_type, branch_id, fiscal_year, month)` — fetches policy rules, active branch budget, and approval workflow levels.

### API Tools (Expense Backend `apps/api`)
4. `create_claim(claim, trace_id=None)` — `POST /claims`
5. `get_claim_status(claim_id, trace_id=None)` — `GET /claims/{claim_id}/status`
6. `submit_claim(claim_id, actor, trace_id=None)` — `POST /claims/{claim_id}/submit`
7. `update_claim(claim_id, modified_by, ...)` — `PATCH /claims/{claim_id}`

### Resources & Prompts
- **Resource:** `expense://policy/rules` — deterministic 45-day, document, and amount-reconciliation rules.
- **Prompt:** `triage_expense_claim(claim_id)` — step-by-step workflow prompt for reviewing and submitting a claim.

## Run

```powershell
.\.venv\Scripts\python.exe -m apps.mcp.server
```

All database, backend URL, timeout, and transport settings are loaded from `.env` (`DB_*`, `MCP_SERVER_NAME`, `MCP_TRANSPORT`, `EXPENSE_API_BASE_URL`, `EXPENSE_API_TIMEOUT_SECONDS`).

## Integration in this repository

The existing employee and draft app uses `apps.api.main:app` on port 8000.
For an isolated development database with the Opera schema, start the optional
claim API in a separate terminal:

```powershell
.\.venv\Scripts\python.exe -m uvicorn apps.api.opera_app:app --host 127.0.0.1 --port 8001
```

Set DB_NAME, DB_USER and the matching connection settings in your own .env
before calling database tools. The worker can start the MCP server over stdio
with ExpenseMCPClient. Its backend API tools default to port 8001.

This ZIP does not include the Opera schema. The conversational draft database
and its two tables are separate. The MCP tools are available for integration;
the claim screen can run the read-only vendor check once a draft reaches ready_for_policy. Use the claim mutation
tools only with an isolated development copy until real authorization and the
intended production datastore are defined.
For local HTTP transport, set MCP_TRANSPORT=streamable-http and start the MCP server explicitly. The worker defaults to http://127.0.0.1:8002/mcp for that transport.

The employee screen uses get_expense_policy_options to fetch configured expense types and active branches.
The read-only MCP server can use the existing DATABASE_URL when DB_NAME is unset.
