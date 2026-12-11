// Thin state & checkpoint UI renderer driven by backend session_status and policy_review.
let policyTurn = null;

function renderQuickOptions(options) {
  if (!Array.isArray(options) || !options.length) return;
  const wrap = document.createElement("li");
  wrap.className = "message message-assistant";
  const box = document.createElement("div");
  box.className = "quick-options";

  for (const item of options.slice(0, 8)) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "quick-option-btn";
    btn.textContent = item.name;
    btn.addEventListener("click", () => {
      wrap.remove();
      messageInput.value = item.name;
      conversationForm.requestSubmit();
    });
    box.append(btn);
  }
  wrap.append(box);
  conversation.append(wrap);
  window.agentUI?.scrollThreadToBottom();
}

function renderPolicyCards(result) {
  if (!result) return;
  const kind = result.status === "passed" ? "ok" : result.status === "needs_correction" ? "warn" : "";
  window.agentUI?.renderCheckCard("Policy & Vendor Check", result.status.replaceAll("_", " "), kind, result.message);

  if (result.duplicate) {
    const dupKind = result.duplicate.status === "clear" ? "ok" : result.duplicate.status === "exact_match" ? "err" : "warn";
    window.agentUI?.renderCheckCard(
      "Duplicate Verification (MCP)",
      result.duplicate.status.replaceAll("_", " "),
      dupKind,
      result.duplicate.message,
    );
  }
  if (result.budget) {
    const budgetKind = result.budget.status === "within_budget" ? "ok" : "warn";
    window.agentUI?.renderCheckCard(
      "Branch Budget Check (MCP)",
      result.budget.status.replaceAll("_", " "),
      budgetKind,
      result.budget.message,
    );
  }
}

function renderDecision(turn, stage) {
  const row = document.createElement("li");
  row.className = "claim-decision";
  const labelSpan = document.createElement("span");
  labelSpan.className = "decision-label";
  labelSpan.textContent = stage === "review" ? "Human checkpoint · Confirm & submit claim" : "Human checkpoint · Create claim";
  row.append(labelSpan);

  for (const [label, accept] of [
    [stage === "review" ? "Confirm & create claim" : "Create claim", true],
    [stage === "review" ? "Reject" : "Reject creation", false],
  ]) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    if (!accept) button.className = "secondary";
    row.append(button);
    button.addEventListener("click", async () => {
      const expected = stage === "review" ? "confirmation" : "creation_decision";
      if (policyTurn !== turn || draft?.revision !== turn.revision || turn.field !== expected) return;
      turn.field = "busy";
      for (const action of row.querySelectorAll("button")) action.disabled = true;
      let confirmed = stage !== "review";
      try {
        if (!accept) {
          window.agentUI?.beginTrace("Recording human decision");
          window.agentUI?.addTraceStep(`Selected "${label}"`, "human.gate");
          const saved = await post(
            turn.url + "/reject",
            JSON.stringify({ revision: turn.revision, stage }),
            { "Content-Type": "application/json" },
          );
          window.agentUI?.endTrace("done", "Decision recorded");
          if (policyTurn === turn) showDraft(saved);
        } else if (stage === "review") {
          window.agentUI?.setAgentStatus("Confirming…", "working");
          window.agentUI?.beginTrace("Confirming draft review");
          window.agentUI?.addTraceStep("Re-verifying policy & budget via MCP", "mcp.get_expense_policy");
          const saved = await post(
            turn.url + "/confirm-review",
            JSON.stringify({ ...turn.inputs, revision: turn.revision, confirmation: "Confirm draft", reviewed_budget: turn.budget }),
            { "Content-Type": "application/json" },
          );
          window.agentUI?.endTrace("done", "Review confirmed");
          if (policyTurn !== turn) return;
          confirmed = true;
          syncDraftChrome(saved);
          turn.revision = saved.revision;
          await creationReply(turn);
          if (policyTurn === turn) row.remove();
        } else {
          await creationReply(turn);
          if (policyTurn === turn) row.remove();
        }
      } catch (error) {
        window.agentUI?.endTrace("error", "Action failed");
        if (policyTurn !== turn) return;
        if (stage === "review" && confirmed) {
          row.remove();
          turn.field = "creation_decision";
          window.agentUI?.setAgentStatus("Ready to create", "ready");
          chatLine("assistant", error.message);
          renderDecision(turn, "creation");
          return;
        }
        turn.field = expected;
        for (const action of row.querySelectorAll("button")) action.disabled = false;
        chatLine("assistant", error.message);
      }
    });
  }
  conversation.append(row);
  window.agentUI?.scrollThreadToBottom();
}

function renderExceptionGate(turn, escalationReason) {
  const row = document.createElement("li");
  row.className = "claim-decision";
  const labelSpan = document.createElement("span");
  labelSpan.className = "decision-label";
  labelSpan.textContent = `Human exception review · ${escalationReason || "risk_flagged"}`;
  row.append(labelSpan);

  for (const [label, decision, primary] of [
    ["Approve exception", "approve_exception", true],
    ["Request employee fix", "request_employee_fix", false],
    ["Reject", "reject", false],
  ]) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = label;
    if (!primary) btn.className = "secondary";
    btn.addEventListener("click", async () => {
      for (const b of row.querySelectorAll("button")) b.disabled = true;
      try {
        const saved = await post(
          turn.url + "/exception-decision",
          JSON.stringify({ revision: turn.revision, decision }),
          { "Content-Type": "application/json" },
        );
        if (policyTurn === turn) showDraft(saved);
      } catch (err) {
        for (const b of row.querySelectorAll("button")) b.disabled = false;
        chatLine("assistant", err.message);
      }
    });
    row.append(btn);
  }
  conversation.append(row);
  window.agentUI?.scrollThreadToBottom();
}

async function creationReply(turn, message) {
  window.agentUI?.setAgentStatus("Creating claim…", "working");
  window.agentUI?.beginTrace("Creating claim via MCP");
  window.agentUI?.addTraceStep("Validating line item & invoking create_claim", "mcp.create_claim");
  const result = await post(
    turn.url + "/prepare-creation",
    JSON.stringify({ revision: turn.revision, decision: "approve", message }),
    { "Content-Type": "application/json" },
  );
  window.agentUI?.endTrace("done", result.created ? "Claim created in backend" : "Line item clarification");
  if (policyTurn === turn) {
    turn.field = result.created ? "created" : "creation";
    if (result.created) {
      window.agentUI?.renderCheckCard("Claim Created", "submitted to backend", "ok", result.message);
      window.agentUI?.setAgentStatus("Completed", "done");
    } else {
      chatLine("assistant", result.message);
      window.agentUI?.setAgentStatus("Needs input", "attention");
    }
  }
}

function renderUnifiedTurn(turnData) {
  policyTurn = null;
  if (!turnData?.draft) return;

  const current = turnData.draft;
  const turn = {
    url: "/claims/drafts/" + encodeURIComponent(current.id),
    revision: current.revision,
    inputs: { ...(turnData.inputs || {}), revision: current.revision },
    budget: turnData.policy_review?.budget?.message || "",
    field: "chat",
  };
  policyTurn = turn;

  if (turnData.approver_brief && turnData.session_status === "awaiting_confirmation") {
    window.agentUI?.renderCheckCard("Approver Evidence Brief", "grounded", "ok", turnData.approver_brief);
  }
  if (turnData.policy_review) {
    renderPolicyCards(turnData.policy_review);
  }
  if (turnData.reply) {
    chatLine("assistant", turnData.reply);
  }
  if (turnData.quick_options?.length) {
    renderQuickOptions(turnData.quick_options);
  }

  if (turnData.session_status === "escalated") {
    window.agentUI?.setAgentStatus("Escalated", "error");
    renderExceptionGate(turn, turnData.escalation_reason);
  } else if (turnData.session_status === "awaiting_confirmation") {
    const isException = turnData.policy_review?.status === "escalated";
    turn.field = "confirmation";
    window.agentUI?.setAgentStatus(isException ? "Exception review" : "Awaiting confirm", "attention");
    window.agentUI?.selectInspectorTab("tab-checks");
    renderDecision(turn, "review");
  } else if (turnData.session_status === "awaiting_creation") {
    turn.field = "creation_decision";
    window.agentUI?.setAgentStatus("Ready to create", "ready");
    renderDecision(turn, "creation");
  } else if (turnData.session_status === "completed") {
    turn.field = "created";
    window.agentUI?.setAgentStatus("Completed", "done");
  } else if (turnData.session_status === "rejected") {
    window.agentUI?.setAgentStatus("Rejected", "error");
  } else {
    window.agentUI?.setAgentStatus("Needs input", "attention");
  }
}

async function restoreDraftThread(current) {
  policyTurn = null;
  if (!current) return;
  const turn = {
    url: "/claims/drafts/" + encodeURIComponent(current.id),
    revision: current.revision,
    field: "chat",
    inputs: {},
    budget: "",
  };
  policyTurn = turn;
  try {
    const response = await fetch(turn.url + "/thread");
    if (!response.ok) throw new Error("Could not load the saved conversation.");
    const threads = await response.json();
    if (policyTurn !== turn) return;

    conversation.replaceChildren();
    for (const msg of current.messages || []) chatLine(msg.role, msg.content);
    for (const row of threads) {
      for (const entry of row.messages || []) {
        chatLine(entry.role, entry.content);
      }
    }
    window.agentUI?.replaySessionTraces();

    const currentThread = threads.find((item) => item.revision === current.revision);
    const savedState = currentThread?.state || {};
    turn.inputs = { ...savedState, revision: current.revision };
    const latestReview = savedState.latest_policy_review || null;
    turn.budget = latestReview?.budget?.message || "";
    window.agentUI?.updateInspectorChecks(current, { inputs: turn.inputs, result: latestReview });

    if (savedState.rejected_stage || savedState.exception_decision === "reject") {
      window.agentUI?.setAgentStatus("Rejected", "error");
      return;
    }
    if (savedState.creation?.claim_id) {
      turn.field = "created";
      window.agentUI?.setAgentStatus("Completed", "done");
      return;
    }
    if (savedState.review_confirmed || current.messages.at(-1)?.content.startsWith("Draft review confirmed for INR ")) {
      const lastThreadMsg = (currentThread?.messages || []).at(-1);
      if (
        lastThreadMsg?.role === "assistant" &&
        !lastThreadMsg.content.startsWith("Expense Backend request failed") &&
        !lastThreadMsg.content.startsWith("A claim creation attempt is already recorded")
      ) {
        turn.field = "creation";
        window.agentUI?.setAgentStatus("Needs input", "attention");
        return;
      }
      turn.field = "creation_decision";
      window.agentUI?.setAgentStatus("Ready to create", "ready");
      renderDecision(turn, "creation");
      return;
    }
    if (latestReview && ["passed", "escalated"].includes(latestReview.status)) {
      renderPolicyCards(latestReview);
      turn.field = "confirmation";
      window.agentUI?.setAgentStatus(latestReview.status === "escalated" ? "Exception review" : "Awaiting confirm", "attention");
      renderDecision(turn, "review");
      return;
    }
    if (latestReview) {
      renderPolicyCards(latestReview);
      window.agentUI?.setAgentStatus("Needs correction", "attention");
    }
  } catch (error) {
    window.agentUI?.setAgentStatus("Error", "error");
    chatLine("assistant", error.message);
  }
}

document.addEventListener("expense:turn", (event) => renderUnifiedTurn(event.detail));
document.addEventListener("expense:draft", (event) => restoreDraftThread(event.detail));

async function handlePolicyReply(message) {
  const turn = policyTurn;
  if (!turn || turn.field !== "creation") return false;
  chatLine("employee", message);
  messageInput.value = "";
  window.agentUI?.autoResizeTextarea();
  try {
    await creationReply(turn, message);
  } catch (error) {
    chatLine("assistant", error.message);
  }
  return true;
}
