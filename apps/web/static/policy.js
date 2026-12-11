// =============================================================================
// POLICY & HUMAN CHECKPOINT UI (loaded right after review.js)
// -----------------------------------------------------------------------------
// Where this fits in the flow:
//   1. review.js handles login, file upload, and streaming /agent/turn/stream.
//   2. When a turn returns with a draft, review.js fires custom DOM events:
//        - "expense:turn"  -> renderUnifiedTurn() renders policy cards, quick chips, and decision buttons
//        - "expense:draft" -> restoreDraftThread() reloads saved thread & checkpoint state after refresh
//   3. Clicking checkpoint buttons calls main.py endpoints:
//        - "Confirm draft"    -> POST /claims/drafts/{id}/confirm-review
//        - "Approve creation" -> POST /claims/drafts/{id}/prepare-creation (creates claim in Opera :8001)
//        - "Reject"           -> POST /claims/drafts/{id}/reject
//        - Escalation gate    -> POST /claims/drafts/{id}/exception-decision
// =============================================================================
let policyTurn = null;

// Renders clickable quick-reply chips (e.g. expense categories or branch names) when the agent sets ask_field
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

// Displays Policy/Vendor, Duplicate (MCP), and Branch Budget (MCP) status cards in the chat thread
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

// Renders the two human-in-the-loop checkpoints:
//   stage === "review"   -> "Confirm draft" / "Reject review"
//   stage === "creation" -> "Approve creation" / "Reject creation"
function renderDecision(turn, stage) {
  const row = document.createElement("li");
  row.className = "claim-decision";
  const labelSpan = document.createElement("span");
  labelSpan.className = "decision-label";
  labelSpan.textContent = stage === "review" ? "Human checkpoint · Confirm draft" : "Human checkpoint · Create claim";
  row.append(labelSpan);

  for (const [label, accept] of [
    [stage === "review" ? "Confirm draft" : "Approve creation", true],
    [stage === "review" ? "Reject review" : "Reject creation", false],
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
          window.agentUI?.beginTrace("Confirming draft review");
          window.agentUI?.addTraceStep("Re-verifying policy & budget via MCP", "mcp.get_expense_policy");
          const saved = await post(
            turn.url + "/confirm-review",
            JSON.stringify({ ...turn.inputs, revision: turn.revision, confirmation: "Confirm draft", reviewed_budget: turn.budget }),
            { "Content-Type": "application/json" },
          );
          window.agentUI?.endTrace("done", "Review confirmed");
          if (policyTurn === turn) showDraft(saved);
        } else {
          await creationReply(turn);
          if (policyTurn === turn) row.remove();
        }
      } catch (error) {
        window.agentUI?.endTrace("error", "Action failed");
        if (policyTurn !== turn) return;
        turn.field = expected;
        for (const action of row.querySelectorAll("button")) action.disabled = false;
        chatLine("assistant", error.message);
      }
    });
  }
  conversation.append(row);
  window.agentUI?.scrollThreadToBottom();
}

// Renders reviewer controls when the claim is escalated (e.g. budget exceeded or prompt injection suspected)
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

// Called from renderDecision() (when clicking "Approve creation") or handlePolicyReply() (when replying with a line item).
// Sends POST /claims/drafts/{id}/prepare-creation -> main.py -> claim_threads.py -> MCP create_claim -> Opera :8001
async function creationReply(turn, message) {
  window.agentUI?.setAgentStatus("Creating claim…", "working"); // Show "Creating claim…" in the top status pill
  window.agentUI?.beginTrace("Creating claim via MCP"); // Open a new collapsible activity trace in the chat
  window.agentUI?.addTraceStep("Validating line item & invoking create_claim", "mcp.create_claim"); // Log the MCP create_claim step inside the trace
  const result = await post( // Send the approval (and optional line-item message) to the backend
    turn.url + "/prepare-creation", // Endpoint: /claims/drafts/<draft_id>/prepare-creation
    JSON.stringify({ revision: turn.revision, decision: "approve", message }), // Current draft revision + "approve" + user message
    { "Content-Type": "application/json" }, // Tell server the body is JSON
  );
  window.agentUI?.endTrace("done", result.created ? "Claim created in backend" : "Line item clarification"); // Mark the trace finished
  if (policyTurn === turn) { // Only update UI if the user hasn't switched to a different draft meanwhile
    turn.field = result.created ? "created" : "creation"; // If created -> lock as "created"; if backend asked a question -> set "creation" so next chat reply goes to handlePolicyReply()
    if (result.created) { // Backend successfully inserted the real claim in Opera (:8001)
      window.agentUI?.renderCheckCard("Claim Created", "submitted to backend", "ok", result.message); // Show green "Claim Created" card in chat
      window.agentUI?.setAgentStatus("Completed", "done"); // Set top status pill to "Completed"
    } else { // Backend needs more info (e.g., missing line-item description)
      chatLine("assistant", result.message); // Print the agent's follow-up question in chat
      window.agentUI?.setAgentStatus("Needs input", "attention"); // Set top status pill to "Needs input"
    }
  }
}

// Main entry point after an agent turn finishes (triggered by review.js via "expense:turn" event).
// Renders cards + assistant reply + quick chips, then shows the right checkpoint buttons for session_status.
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

// Restores conversation messages, policy cards, and pending checkpoint buttons when reopening a draft
// (triggered by review.js:showDraft via "expense:draft" event).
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
      turn.field = "creation_decision";
      window.agentUI?.setAgentStatus("Ready to create", "ready");
      chatLine("assistant", "The review is saved. Approve creation to create the claim in the Expense Backend.");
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

// Event bridge from review.js -> policy.js
document.addEventListener("expense:turn", (event) => renderUnifiedTurn(event.detail)); // Runs when review.js finishes /agent/turn/stream and sends turn data
document.addEventListener("expense:draft", (event) => restoreDraftThread(event.detail)); // Runs when review.js loads/reopens an existing draft

// Called first inside review.js conversationForm submit handler (review.js -> handlePolicyReply).
// Intercepts your chat message ONLY when the agent is waiting for a line-item description during claim creation.
async function handlePolicyReply(message) {
  const turn = policyTurn; // Grab the current active policy/creation turn state in memory
  if (!turn || turn.field !== "creation") return false; // Not waiting for a line-item answer? Return false so review.js runs the normal /agent/turn/stream chat flow
  chatLine("employee", message); // Show your typed line-item reply in the chat thread
  messageInput.value = ""; // Clear the chat input box
  window.agentUI?.autoResizeTextarea(); // Shrink the chat input box back to default height
  try {
    await creationReply(turn, message); // Send your reply to POST /claims/drafts/{id}/prepare-creation to create the claim
  } catch (error) {
    chatLine("assistant", error.message); // If claim creation throws an error, display it as an assistant message
  }
  return true; // Tell review.js we handled this submit, so it stops and does NOT call /agent/turn/stream
}
