# MCP tool contract

The first server milestone is a local stdio server using the official Python SDK. The worker owns the client. Implement database reads first, then backend writes after authorization and version checks are available.

| Tool | Inputs | Expected result |
| --- | --- | --- |
| get_claim_details | claim ID | Current version and claim fields |
| check_duplicate | claim ID, bill fingerprint | Match references scoped to the caller |
| get_expense_policy | claim ID | Applicable policy and budget period |
| get_claim_status | claim ID | Status and version |
| update_claim | claim ID, expected version, allowed edits, idempotency key | Updated draft version |
| submit_claim | claim ID, expected version, idempotency key | Rule-based routing result |

Bind identity, step and claim scope to the server-side session. Reject stale checks before routing. Log tool name, outcome and duration using redacted identifiers. Approval and payment belong to human-authorized backend endpoints.
