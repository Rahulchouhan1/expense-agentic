// A pending question belongs to one draft revision. Only that question consumes the next reply.
let policyTurn = null;
const questions = {
  expense_id: "Which expense type should I use?",
  branch_id: "Which branch is this claim for?",
  receipt_date: "What date is printed on the receipt? Please use YYYY-MM-DD.",
  confirmed_vendor: "What vendor name is printed on the receipt?",
  bill_number: "What bill or voucher number is printed on the receipt?",
};

function choices(turn, field) {
  if (field === "expense_id") return turn.options?.expenses || [];
  if (field === "branch_id") return turn.options?.branches || [];
  return [];
}

function renderQuickOptions(turn, field) {
  const options = choices(turn, field);
  if (!options.length) return;
  const wrap = document.createElement("li");
  wrap.className = "message message-assistant";
  const box = document.createElement("div");
  box.className = "quick-options";

  const visible = options.slice(0, 8);
  for (const item of visible) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "quick-option-btn";
    btn.textContent = item.name;
    btn.addEventListener("click", () => {
      if (policyTurn !== turn || turn.field !== field) return;
      wrap.remove();
      messageInput.value = item.name;
      conversationForm.requestSubmit();
    });
    box.append(btn);
  }
  if (options.length > 8) {
    const more = document.createElement("button");
    more.type = "button";
    more.className = "quick-option-btn";
    more.textContent = `+${options.length - 8} more (type options)`;
    more.addEventListener("click", () => {
      if (policyTurn !== turn || turn.field !== field) return;
      messageInput.value = "options";
      conversationForm.requestSubmit();
    });
    box.append(more);
  }
  wrap.append(box);
  conversation.append(wrap);
  window.agentUI?.scrollThreadToBottom();
}

function ask(turn, field) {
  turn.field = field;
  const options = choices(turn, field);
  const hint = options.length ? " Pick an option below or type its name." : "";
  chatLine("assistant", questions[field] + hint);
  renderQuickOptions(turn, field);
  window.agentUI?.setAgentStatus("Needs input", "attention");
}

function renderChecks(turn, result) {
  window.agentUI?.updateInspectorChecks(draft, { inputs: turn.inputs, result });

  const vendorKind = result.status === "passed" ? "ok" : result.status === "needs_correction" ? "warn" : "";
  window.agentUI?.renderCheckCard(
    "Policy & Vendor Check",
    result.status.replaceAll("_", " "),
    vendorKind,
    result.message,
  );

  if (result.status === "needs_correction") {
    window.agentUI?.syncPipelineFromDraft(draft, { policyStatus: "needs_correction" });
    return ask(turn, "confirmed_vendor");
  }

  if (result.duplicate) {
    const dupKind = result.duplicate.status === "clear" ? "ok" : result.duplicate.status === "exact_match" ? "err" : "warn";
    window.agentUI?.renderCheckCard(
      "Duplicate Verification (MCP)",
      result.duplicate.status.replaceAll("_", " "),
      dupKind,
      result.duplicate.message,
    );
  }
  if (result.duplicate?.status === "needs_reference") {
    window.agentUI?.syncPipelineFromDraft(draft, { policyStatus: "needs_correction" });
    return ask(turn, "bill_number");
  }

  turn.field = "retry";
  if (!result.budget) {
    chatLine("assistant", "You can correct the claim in chat or type retry to repeat the checks.");
    window.agentUI?.syncPipelineFromDraft(draft, { policyStatus: "attention" });
    window.agentUI?.setAgentStatus("Needs review", "attention");
    return;
  }

  const budgetKind = result.budget.status === "within_budget" ? "ok" : "warn";
  window.agentUI?.renderCheckCard(
    "Branch Budget Check (MCP)",
    result.budget.status.replaceAll("_", " "),
    budgetKind,
    result.budget.message,
  );

  if (result.budget.status === "pending") {
    window.agentUI?.syncPipelineFromDraft(draft, { policyStatus: "attention" });
    window.agentUI?.setAgentStatus("Budget pending", "attention");
    chatLine("assistant", "Budget data is unavailable right now. You can retry later or reject to edit.");
    return;
  }

  turn.field = "confirmation";
  turn.budget = result.budget.message;
  const isException = result.budget.status === "exception_required" || result.status === "escalated";
  window.agentUI?.syncPipelineFromDraft(draft, { policyStatus: isException ? "attention" : "passed", awaitingConfirm: true });
  window.agentUI?.setAgentStatus(isException ? "Exception review" : "Awaiting confirm", "attention");
  window.agentUI?.selectInspectorTab("tab-checks");

  const label = (field) => choices(turn, field).find((item) => item.id === turn.inputs[field])?.name;
  const exceptionBanner = isException
    ? ` Escalation required (${result.escalation_reason || "budget_exceeded"}).`
    : "";
  const message = `Please verify ${formatINR.format(draft.claimed_paise / 100)} for ${label("expense_id")} at ${label("branch_id")}, dated ${turn.inputs.receipt_date}.${exceptionBanner} Confirm the review or reject it to make changes.`;
  chatLine("assistant", message);
  renderDecision(turn, "review");
}

function renderDecision(turn, stage) {
  const row = document.createElement("li");
  row.className = "claim-decision";
  const labelSpan = document.createElement("span");
  labelSpan.className = "decision-label";
  labelSpan.textContent = stage === "review" ? "Human checkpoint · Confirm draft" : "Human checkpoint · Create claim";
  row.append(labelSpan);

  for (const [label, accept] of [[stage === "review" ? "Confirm draft" : "Approve creation", true],
                                 [stage === "review" ? "Reject review" : "Reject creation", false]]) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    if (!accept) button.className = "secondary";
    row.append(button);
    button.addEventListener("click", async () => {
      const expected = stage === "review" ? "confirmation" : "creation_decision";
      if (expenseFlowDebug) debugger; // Inspect the stage and selected decision.
      if (policyTurn !== turn || draft?.revision !== turn.revision || turn.field !== expected) return;
      turn.field = "busy";
      for (const action of row.querySelectorAll("button")) action.disabled = true;
      try {
        if (!accept) {
          window.agentUI?.beginTrace("Recording human decision");
          window.agentUI?.addTraceStep(`Selected "${label}"`, "human.gate");
          const saved = await post(turn.url + "/reject", JSON.stringify({ revision: turn.revision, stage }),
            { "Content-Type": "application/json" });
          window.agentUI?.endTrace("done", "Decision recorded");
          if (policyTurn === turn) showDraft(saved);
        } else if (stage === "review") {
          window.agentUI?.beginTrace("Confirming draft review");
          window.agentUI?.addTraceStep("Re-verifying policy & budget via MCP", "mcp.get_expense_policy");
          const saved = await post(turn.url + "/confirm-review",
            JSON.stringify({ ...turn.inputs, confirmation: "Confirm draft", reviewed_budget: turn.budget }),
            { "Content-Type": "application/json" });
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

async function savePolicyTurn(turn, message, answer) {
  await post(turn.url + "/thread", JSON.stringify({
    revision: turn.revision, inputs: turn.inputs, message, answer,
  }), { "Content-Type": "application/json" });
}

async function showChecks(turn, result, message) {
  const before = conversation.children.length;
  renderChecks(turn, result);
  const answer = [...conversation.children].slice(before)
    .map((item) => item.querySelector("p")?.textContent).filter(Boolean).join("\n").slice(0, 1500);
  await savePolicyTurn(turn, message, answer);
}

async function applyPolicyPlan(turn, data, message, restoring = false) {
  if (policyTurn !== turn) return;
  if (data.options) turn.options = data.options;
  turn.inputs = { ...data.inputs, revision: turn.revision };
  window.agentUI?.updateInspectorChecks(draft, { inputs: turn.inputs, result: data.result || null });
  if (data.agent_actions?.length) {
    for (const act of data.agent_actions) {
      window.agentUI?.addTraceStep(`Agent chose ${act}`, `policy_agent.${act}`);
    }
  }
  if (expenseFlowDebug) debugger; // Inspect agent_actions and the resolved inputs.
  if (data.result) {
    window.agentUI?.endTrace("done", "Policy & MCP checks complete");
    if (restoring) renderChecks(turn, data.result);
    else await showChecks(turn, data.result, message);
  } else if (data.next_field) {
    window.agentUI?.endTrace("done", "Clarification needed");
    ask(turn, data.next_field);
    if (!restoring) await savePolicyTurn(turn, message, questions[data.next_field]);
  } else {
    window.agentUI?.endTrace("done");
  }
}

async function advance(turn, message, restoring = false) {
  turn.field = "busy";
  window.agentUI?.setAgentStatus("Checking policy…", "working");
  window.agentUI?.beginTrace("Resolving policy & catalog inputs");
  window.agentUI?.addTraceStep("Evaluating missing fields & catalog matches", "policy_agent.resolve");
  const data = await post(turn.url + "/resolve-policy?revision=" + turn.revision,
    JSON.stringify(turn.inputs), { "Content-Type": "application/json" });
  await applyPolicyPlan(turn, data, message, restoring);
}

async function creationReply(turn, message) {
  window.agentUI?.setAgentStatus("Creating claim…", "working");
  window.agentUI?.beginTrace("Creating claim via MCP");
  window.agentUI?.addTraceStep("Validating line item & invoking create_claim", "mcp.create_claim");
  const result = await post(turn.url + "/prepare-creation",
    JSON.stringify({ revision: turn.revision, decision: "approve", message }), { "Content-Type": "application/json" });
  window.agentUI?.endTrace(result.created ? "done" : "done", result.created ? "Claim created in backend" : "Line item clarification");
  if (policyTurn === turn) {
    turn.field = result.created ? "created" : "creation";
    if (result.created) {
      window.agentUI?.renderCheckCard("Claim Created", "submitted to backend", "ok", result.message);
      window.agentUI?.syncPipelineFromDraft(draft, { confirmed: true, created: true });
      window.agentUI?.setAgentStatus("Completed", "done");
    } else {
      chatLine("assistant", result.message);
      window.agentUI?.setAgentStatus("Needs input", "attention");
    }
  }
}

async function streamAgentRun(turn, current, existingInputs = {}) {
  window.agentUI?.setAgentStatus("Agent investigating…", "working");
  window.agentUI?.beginTrace("Bounded Agent · MCP Investigation");
  const response = await fetch(turn.url + "/agent-run/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ revision: current.revision, inputs: existingInputs, use_tool_loop: true }),
  });
  if (!response.ok || !response.body) {
    throw new Error("Agent stream unavailable");
  }
  let pending = "";
  let finalRun = null;
  for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
    pending += chunk;
    const lines = pending.split("\n");
    pending = lines.pop();
    for (const line of lines) {
      if (!line) continue;
      const ev = JSON.parse(line);
      if (ev.type === "plan") window.agentUI?.renderAgentPlan(ev.steps, ev.title || "Dynamic agent plan");
      if (ev.type === "thought") window.agentUI?.addTraceStep(ev.message, "agent.plan");
      if (ev.type === "reflection") window.agentUI?.addTraceStep(ev.message, "ocr.reflect");
      if (ev.type === "tool_call") window.agentUI?.addTraceStep(ev.message || `Calling ${ev.tool}`, ev.tool || "mcp.tool");
      if (ev.type === "tool_result") window.agentUI?.addTraceStep(ev.message || `${ev.tool} done`, `${ev.tool || "mcp"}:result`);
      if (ev.type === "error") throw new Error(ev.message);
      if (ev.type === "result") finalRun = ev.agent_run;
    }
  }
  window.agentUI?.endTrace("done", "Agent investigation complete");
  return finalRun;
}

function renderExceptionGate(turn, run) {
  const row = document.createElement("li");
  row.className = "claim-decision";
  const labelSpan = document.createElement("span");
  labelSpan.className = "decision-label";
  labelSpan.textContent = `Human exception review · ${run.escalation_reason || "risk_flagged"}`;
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

async function startChecks(current) {
  policyTurn = null;
  if (!current) return;
  const turn = { url: "/claims/drafts/" + encodeURIComponent(current.id), revision: current.revision, field: "busy" };
  policyTurn = turn;
  try {
    const response = await fetch(turn.url + "/thread");
    if (!response.ok) throw new Error("Could not load the saved policy conversation.");
    const threads = await response.json();
    if (policyTurn !== turn) return;
    const messages = current.messages;
    conversation.replaceChildren();
    messages.forEach((message, index) => {
      chatLine(message.role, message.content);
      if (message.role === "assistant") {
        for (const entry of threads.find((item) => item.revision === (message.revision ?? Math.floor(index / 2) + 1))?.messages ?? []) {
          chatLine(entry.role, entry.content);
        }
      }
    });
    window.agentUI?.replaySessionTraces();
    const currentThread = threads.find((item) => item.revision === current.revision);
    if (currentThread?.state.rejected_stage || currentThread?.state.exception_decision === "reject") {
      window.agentUI?.syncPipelineFromDraft(current, { rejected: true });
      window.agentUI?.setAgentStatus("Rejected", "error");
      policyTurn = null;
      return;
    }
    if (currentThread?.state.review_confirmed || messages.at(-1)?.content.startsWith("Draft review confirmed for INR ")) {
      if (currentThread?.state.creation?.claim_id) {
        turn.field = "created";
        window.agentUI?.syncPipelineFromDraft(current, { confirmed: true, created: true });
        window.agentUI?.setAgentStatus("Completed", "done");
      } else {
        turn.field = "creation_decision";
        window.agentUI?.syncPipelineFromDraft(current, { confirmed: true, created: false });
        window.agentUI?.setAgentStatus("Ready to create", "ready");
        chatLine("assistant", "The review is saved. Approve creation to create the claim in the Expense Backend.");
        renderDecision(turn, "creation");
      }
      return;
    }
    if (current.status !== "ready_for_policy") {
      policyTurn = null;
      return;
    }
    const saved = threads.find((item) => item.revision === current.revision)?.state;
    const optionsRes = await fetch("/claims/policy-options");
    if (!optionsRes.ok) throw new Error("Could not load the policy catalog.");
    turn.options = await optionsRes.json();
    if (policyTurn !== turn) return;

    if (saved) {
      turn.inputs = saved;
      await advance(turn, undefined, true);
      return;
    }

    try {
      const run = await streamAgentRun(turn, current, {});
      if (policyTurn !== turn || !run) return;
      turn.inputs = { ...(run.resolved_inputs || {}), revision: current.revision };
      window.agentUI?.updateInspectorChecks(draft, { inputs: turn.inputs, result: run.policy_review || null });

      if (run.escalation_reason === "prompt_injection_suspected") {
        window.agentUI?.renderCheckCard("Security & Risk Brief", "escalated", "err", run.approver_brief || "Suspicious instructions detected.");
        window.agentUI?.setAgentStatus("Escalated", "error");
        renderExceptionGate(turn, run);
        return;
      }
      if (run.policy_review) {
        if (run.approver_brief) {
          window.agentUI?.renderCheckCard("Approver Evidence Brief", "grounded", "ok", run.approver_brief);
        }
        await showChecks(turn, run.policy_review, undefined);
        return;
      }
      if (run.missing_fields?.length) {
        ask(turn, run.missing_fields[0]);
        await savePolicyTurn(turn, undefined, questions[run.missing_fields[0]]);
        return;
      }
    } catch {
      window.agentUI?.endTrace("done", "Falling back to direct policy resolution");
    }

    const data = await post(turn.url + "/resolve-policy?revision=" + current.revision, "", {});
    await applyPolicyPlan(turn, data);
  } catch (error) {
    window.agentUI?.endTrace("error", "Policy lookup failed");
    if (policyTurn !== turn) return;
    if (turn.field !== "creation") turn.field = "retry";
    chatLine("assistant", error.message);
    window.agentUI?.setAgentStatus("Error", "error");
  }
}

document.addEventListener("expense:draft", (event) => startChecks(event.detail));

async function handlePolicyReply(message) {
  const turn = policyTurn;
  if (!turn) return false;
  const reply = message.trim().toLowerCase();
  const field = turn.field === "confirmation" && reply === "retry" ? "retry" : turn.field;
  if (["retry", "confirmation"].includes(field) && !["retry", "confirm draft"].includes(reply) && turn.inputs) {
    try {
      window.agentUI?.beginTrace("Routing policy reply");
      window.agentUI?.addTraceStep("Evaluating message against MCP policy tools", "route_policy_reply");
      const result = await post(turn.url + "/route-policy-reply",
        JSON.stringify({ revision: turn.revision, inputs: turn.inputs, message }),
        { "Content-Type": "application/json" });
      window.agentUI?.endTrace("done", "Policy check updated");
      if (policyTurn !== turn) return true;
      if (result) {
        chatLine("employee", message);
        messageInput.value = "";
        window.agentUI?.autoResizeTextarea();
        await showChecks(turn, result, message);
        return true;
      }
    } catch (error) {
      window.agentUI?.endTrace("error", "Policy routing failed");
      chatLine("assistant", error.message);
      return true;
    }
  }
  if (field === "retry" && reply !== "retry") return false;
  if (field === "confirmation" || field === "creation_decision") {
    if (field === "confirmation" && !/^(yes|no|approve|confirm(?: draft)?|reject|ok|okay)$/.test(reply)) {
      return false;
    }
    chatLine("assistant", "Choose an action using the checkpoint buttons in the chat.");
    return true;
  }
  if (field === "created") {
    chatLine("assistant", "The claim was created. Start a new claim session for another expense.");
    return true;
  }
  if (field === "busy") {
    chatLine("assistant", "The checks are still running. Your message is in the composer.");
    return true;
  }
  chatLine("employee", message);
  messageInput.value = "";
  window.agentUI?.autoResizeTextarea();
  try {
    if (field === "creation") {
      await creationReply(turn, message);
    } else if (field === "retry") {
      if (turn.inputs) await advance(turn, message);
      else await startChecks(draft);
    } else {
      const catalog = choices(turn, field);
      let value = message.trim();
      if (field === "expense_id" || field === "branch_id") {
        let matches = catalog.filter((item) => item.name.toLowerCase() === reply || String(item.id) === reply);
        if (!matches.length && field === "expense_id" && reply !== "options") {
          try {
            window.agentUI?.beginTrace("Resolving expense type");
            window.agentUI?.addTraceStep(`Matching "${message.trim()}" against catalog`, "resolve_expense_type");
            const resolved = await post("/claims/resolve-expense-type", JSON.stringify({ message }),
              { "Content-Type": "application/json" });
            window.agentUI?.endTrace("done");
            matches = catalog.filter((item) => item.id === resolved.expense_id);
          } catch (error) {
            window.agentUI?.endTrace("error");
            chatLine("assistant", error.message + " Reply with the expense type again, or type options.");
            return true;
          }
        }
        if (matches.length !== 1) {
          const suggestions = reply === "options" ? catalog : catalog.filter((item) => item.name.toLowerCase().includes(reply));
          chatLine("assistant", suggestions.length
            ? "Reply with one name or ID: " + suggestions.map((item) => `${item.name} (${item.id})`).join(", ")
            : "I couldn't identify a unique catalog entry. Type options to see the choices.");
          return true;
        }
        value = matches[0].id;
      } else if (field === "receipt_date") {
        const parsed = new Date(value + "T00:00:00Z");
        if (!/^\d{4}-\d{2}-\d{2}$/.test(value) || Number.isNaN(parsed.valueOf()) || parsed.toISOString().slice(0, 10) !== value) {
          ask(turn, field);
          return true;
        }
      } else if (/^(none|unknown|no number|not available|n\/a)$/i.test(value) || value.length > 250) {
        chatLine("assistant", "This check is pending. Enter the value from the receipt when available.");
        return true;
      }
      turn.inputs[field] = value;
      await advance(turn, message);
    }
  } catch (error) {
    if (field !== "creation") turn.field = "retry";
    chatLine("assistant", error.message);
  }
  return true;
}
