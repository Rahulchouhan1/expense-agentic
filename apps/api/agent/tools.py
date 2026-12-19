from __future__ import annotations
from collections.abc import Callable
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any
from apps.api.auth import AuthenticatedUser
from apps.api.claim_drafts import DraftResponse
from apps.api.policy_review import PolicyInput, PolicyReview
from apps.mcp.schemas import PolicyOptions

_LOCAL_TOOLS: list[dict[str, Any]] = [
    {
        "name": "update_claim_draft",
        "description": (
            "Save or update fields on the current expense draft (claimed_inr, expense_id, branch_id, "
            "receipt_date in YYYY-MM-DD, bill_number, confirmed_vendor, line_item, description). "
            "Returns updated draft state, amount reconciliation, and any remaining missing fields or validation errors."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "claimed_inr": {"type": "number", "description": "Positive claimed amount in INR (e.g. 1000 or 1850.50)"},
                "expense_id": {"type": "integer", "description": "Expense type ID from get_expense_policy_options"},
                "branch_id": {"type": "integer", "description": "Branch ID from user profile or get_expense_policy_options"},
                "receipt_date": {"type": "string", "description": "Bill/receipt date normalized to YYYY-MM-DD"},
                "bill_number": {"type": "string", "description": "Bill or voucher number printed on the receipt"},
                "confirmed_vendor": {"type": "string", "description": "Vendor or merchant name confirmed from the receipt"},
                "line_item": {"type": "string", "description": "Short line-item description for claim creation"},
                "description": {"type": "string", "description": "Short claim description"},
            },
        },
    },
    {
        "name": "run_policy_checks",
        "description": (
            "Run deterministic compliance checks (amount match, 45-day & future-date validation, vendor rule, "
            "duplicate check, and branch budget check) against the current saved draft. "
            "Returns exact findings/errors or passing/escalated policy review."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
]

_MCP_READ_TOOLS = {"get_expense_policy_options", "get_expense_policy", "get_claim_details"}
_ALLOWED_TOOL_NAMES = {tool["name"] for tool in _LOCAL_TOOLS} | _MCP_READ_TOOLS


def _scope_options(options: PolicyOptions, user: AuthenticatedUser) -> PolicyOptions:
    if user.branch_scope == "all":
        return options
    allowed = {b.id for b in user.branches}
    return PolicyOptions(
        expenses=options.expenses,
        branches=[b for b in options.branches if b.id in allowed],
    )


class ClaimTools:
    def __init__(
        self,
        draft: DraftResponse | None,
        state: dict[str, Any],
        user: AuthenticatedUser,
        pool: Any,
        policy_checker: Callable,
        persist_draft_fields: Callable,
        save_thread_state: Callable,
    ) -> None:
        self.draft = draft
        self.state = state
        self.user = user
        self.pool = pool
        self.policy_checker = policy_checker
        self._persist_draft_fields = persist_draft_fields
        self._save_thread_state = save_thread_state
        self.cached_options: PolicyOptions | None = None
        self.latest_review = (
            PolicyReview.model_validate(state["latest_policy_review"])
            if isinstance(state.get("latest_policy_review"), dict)
            else None
        )
        self.collected_events: list[dict[str, Any]] = []

    async def definitions(self) -> list[dict[str, Any]]:
        registered = await self.pool.list_tools_for_llm()
        return [*_LOCAL_TOOLS, *(tool for tool in registered if tool["name"] in _MCP_READ_TOOLS)]

    async def load_scoped_options(self) -> PolicyOptions:
        if self.cached_options is not None:
            return self.cached_options
        resp = await self.pool.call_tool("get_expense_policy_options", {})
        if not resp.ok or not resp.data:
            raise RuntimeError(resp.error or "Could not load expense policy options.")
        self.cached_options = _scope_options(PolicyOptions.model_validate(resp.data), self.user)
        return self.cached_options

    async def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "get_expense_policy_options":
            opts = await self.load_scoped_options()
            return {"ok": True, **opts.model_dump(mode="json")}

        if name == "get_expense_policy":
            branch_id = args.get("branch_id")
            if type(branch_id) is not int:
                return {"ok": False, "error": "branch_id must be an integer."}
            if not self.user.can_access_branch(branch_id):
                return {"ok": False, "error": f"Branch {branch_id} is outside your assigned branches."}
            resp = await self.pool.call_tool("get_expense_policy", args)
            return resp.model_dump(mode="json")

        if name == "get_claim_details":
            resp = await self.pool.call_tool("get_claim_details", args)
            if resp.ok and isinstance(resp.data, dict) and resp.data.get("found"):
                branch_id = resp.data.get("branch_id")
                if branch_id is None or not self.user.can_access_branch(branch_id):
                    return {"ok": False, "error": "You do not have access to this claim."}
            return resp.model_dump(mode="json")

        if name == "update_claim_draft":
            return await self.update_draft(args)
        if name == "run_policy_checks":
            return await self.run_policy_checks()
        return {"ok": False, "error": f"Unknown tool '{name}'."}

    async def update_draft(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.draft is None:
            return {
                "ok": False,
                "error": "No receipt/draft exists yet. Ask the user to attach a receipt first.",
            }
        if self.state.get("creation", {}).get("claim_id"):
            return {"ok": False, "error": "This claim has already been created and cannot be edited."}

        new_paise: int | None = None
        if args.get("claimed_inr") is not None:
            try:
                dec = Decimal(str(args["claimed_inr"]))
            except InvalidOperation:
                return {"ok": False, "error": "claimed_inr must be a valid positive number."}
            if dec <= 0:
                return {"ok": False, "error": "claimed_inr must be greater than 0."}
            new_paise = int((dec * 100).quantize(Decimal("1")))

        new_branch_id: int | None = None
        if args.get("branch_id") is not None:
            try:
                cand_branch = int(args["branch_id"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "branch_id must be an integer."}
            if not self.user.can_access_branch(cand_branch):
                return {
                    "ok": False,
                    "error": f"Branch {cand_branch} is not permitted for your account.",
                }
            opts = await self.load_scoped_options()
            if not any(b.id == cand_branch for b in opts.branches):
                return {"ok": False, "error": f"Branch ID {cand_branch} is not active in the catalog."}
            new_branch_id = cand_branch

        new_expense_id: int | None = None
        selected_expense_name: str | None = None
        if args.get("expense_id") is not None:
            try:
                cand_exp = int(args["expense_id"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "expense_id must be an integer."}
            opts = await self.load_scoped_options()
            exp = next((e for e in opts.expenses if e.id == cand_exp), None)
            if exp is None:
                return {
                    "ok": False,
                    "error": f"Unknown expense_id {cand_exp}. Call get_expense_policy_options to pick a valid ID.",
                }
            new_expense_id = cand_exp
            selected_expense_name = exp.name

        if args.get("receipt_date") is not None:
            raw_date = str(args["receipt_date"]).strip()
            try:
                parsed_dt = date.fromisoformat(raw_date)
            except ValueError:
                return {
                    "ok": False,
                    "error": f"Invalid receipt_date '{raw_date}'. Normalize dates to YYYY-MM-DD.",
                }
            self.state["receipt_date"] = parsed_dt.isoformat()

        for field, limit in (("bill_number", 250), ("confirmed_vendor", 250), ("line_item", 500)):
            if args.get(field) is not None:
                self.state[field] = str(args[field]).strip()[:limit]
        if new_expense_id is not None:
            self.state["expense_id"] = new_expense_id
        if new_branch_id is not None:
            self.state["branch_id"] = new_branch_id

        desc_val = str(args["description"]).strip()[:500] if args.get("description") else None
        self.draft = self._persist_draft_fields(
            self.draft.id,
            self.draft.revision,
            claimed_paise=new_paise,
            category=selected_expense_name,
            description=desc_val,
            branch_id=new_branch_id,
        )

        # Invalidate prior policy check & confirmation when substantive fields change
        self.state.pop("latest_policy_review", None)
        self.state.pop("review_confirmed", None)
        self.latest_review = None
        self._save_thread_state(self.draft.id, self.draft.revision, self.state)

        missing = []
        if self.draft.claimed_paise is None:
            missing.append("claimed_inr")
        elif self.draft.amount_check and self.draft.amount_check.status != "matches":
            missing.append("claimed_inr (must reconcile with receipt total)")
        for req in ("expense_id", "branch_id", "receipt_date"):
            if not self.state.get(req):
                missing.append(req)

        return {
            "ok": True,
            "claimed_inr": (self.draft.claimed_paise / 100) if self.draft.claimed_paise else None,
            "amount_check": self.draft.amount_check.model_dump(mode="json") if self.draft.amount_check else None,
            "state": {k: v for k, v in self.state.items() if k != "latest_policy_review"},
            "missing_for_policy": missing,
        }

    async def run_policy_checks(self) -> dict[str, Any]:
        if self.draft is None:
            return {"ok": False, "error": "No receipt/draft exists yet. Ask the user to attach a receipt."}
        if self.draft.claimed_paise is None:
            return {"ok": False, "error": "claimed_inr is missing. Extract or ask the user for the claimed amount."}
        if self.draft.amount_check and self.draft.amount_check.status != "matches":
            return {
                "ok": False,
                "error": self.draft.amount_check.message,
                "amount_check": self.draft.amount_check.model_dump(mode="json"),
            }

        branch_id = self.state.get("branch_id") or self.draft.branch_id or self.user.effective_branch_id()
        missing = [
            k
            for k, v in (
                ("expense_id", self.state.get("expense_id")),
                ("branch_id", branch_id),
                ("receipt_date", self.state.get("receipt_date")),
            )
            if not v
        ]
        if missing:
            return {
                "ok": False,
                "error": f"Cannot run policy checks yet; missing required fields: {', '.join(missing)}.",
                "missing_fields": missing,
            }

        try:
            p_input = PolicyInput(
                revision=self.draft.revision,
                expense_id=int(self.state["expense_id"]),
                branch_id=int(branch_id),
                receipt_date=date.fromisoformat(str(self.state["receipt_date"])),
                bill_number=str(self.state.get("bill_number") or ""),
                confirmed_vendor=str(self.state.get("confirmed_vendor") or ""),
            )
        except Exception as exc:
            return {"ok": False, "error": f"Invalid policy inputs: {exc}"}

        review = await self.policy_checker(self.draft, p_input)
        self.latest_review = review
        self.state["branch_id"] = int(branch_id)
        self.state["latest_policy_review"] = review.model_dump(mode="json")
        self._save_thread_state(self.draft.id, self.draft.revision, self.state)
        self.collected_events.append({"type": "check", "policy_review": review.model_dump(mode="json")})

        if review.status in ("needs_correction", "pending"):
            return {
                "ok": False,
                "error": review.message,
                "correction_field": review.correction_field,
                "policy_review": review.model_dump(mode="json"),
            }
        return {"ok": True, "policy_review": review.model_dump(mode="json")}
