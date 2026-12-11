// =============================================================================
// MAIN WORKSPACE & AUTH FRONTEND CONTROLLER (apps/web/static/review.js)
// -----------------------------------------------------------------------------
// Startup flow (at bottom of file):
//   bootstrapAuth() -> GET /auth/me
//     - If 401: showLoginScreen() -> user submits loginForm -> POST /auth/login
//     - If 200: applyAuthenticatedUser() -> loads branches, recent drafts, and active session
//
// Chat turn flow:
//   conversationForm submit -> uploads receipt (POST /receipts) if attached
//     -> streamUnifiedTurn() (POST /agent/turn/stream, NDJSON stream)
//     -> dispatches "expense:turn" event to policy.js
// =============================================================================

// DOM references: Login screen & user/branch sidebar controls
const appShell = document.querySelector("#app-shell");
const authScreen = document.querySelector("#auth-screen");
const loginForm = document.querySelector("#login-form");
const loginUsername = document.querySelector("#login-username");
const loginPassword = document.querySelector("#login-password");
const loginError = document.querySelector("#login-error");
const loginSubmit = document.querySelector("#login-submit");
const userCard = document.querySelector("#user-card");
const userFullName = document.querySelector("#user-full-name");
const userRoleBadge = document.querySelector("#user-role-badge");
const userMeta = document.querySelector("#user-meta");
const userBranchPill = document.querySelector("#user-branch-pill");
const activeBranchSelect = document.querySelector("#active-branch-select");
const tempPasswordNote = document.querySelector("#temp-password-note");
const logoutBtn = document.querySelector("#logout-btn");
const sidebar = document.querySelector("#sidebar");
const openSidebarBtn = document.querySelector("#open-sidebar");
const closeSidebarBtn = document.querySelector("#close-sidebar");
const toggleInspectorBtn = document.querySelector("#toggle-inspector");
const themeToggleBtn = document.querySelector("#theme-toggle");

// DOM references: Manual-mode form & right-hand Inspector (receipt preview + extracted fields)
const form = document.querySelector("#receipt-form");
const fileInput = document.querySelector("#receipt");
const extractButton = document.querySelector("#extract");
const status = document.querySelector("#status");
const preview = document.querySelector("#preview");
const openPreview = document.querySelector("#open-preview");
const results = document.querySelector("#results");
const emptyResults = document.querySelector("#empty-results");
const sourceLabel = document.querySelector("#source");
const pageControl = document.querySelector("#page-control");
const pageSelect = document.querySelector("#page");
const fieldList = document.querySelector("#fields");

// DOM references: Chat workspace, composer, file inputs, and inspector check panel
const conversationForm = document.querySelector("#conversation-form");
const conversationPanel = document.querySelector("#conversation-panel");
const manualPanel = document.querySelector("#manual-panel");
const emptyState = document.querySelector("#empty-state");
const threadScroll = document.querySelector("#thread-scroll");
const threadTitle = document.querySelector("#thread-title");
const agentStatusPill = document.querySelector("#agent-status-pill");
const revisionBadge = document.querySelector("#revision-badge");
const checksInspector = document.querySelector("#checks-inspector");
const recentSessionsList = document.querySelector("#recent-sessions");

const conversationFile = document.querySelector("#conversation-file");
const attachedReceipt = document.querySelector("#attached-receipt");
const composerAttachments = document.querySelector("#composer-attachments");
const clearAttachmentBtn = document.querySelector("#clear-attachment");
const composerDropzone = document.querySelector("#composer-dropzone");
const messageInput = document.querySelector("#claim-message");
const sendButton = document.querySelector("#send-message");
const attachButton = document.querySelector("#attach-receipt");
const replacementFile = document.querySelector("#replacement-file");
const newClaimButton = document.querySelector("#new-claim");
const conversation = document.querySelector("#conversation");
const draftSummary = document.querySelector("#draft-summary");
const modeButton = document.querySelector("#change-mode");

const tabButtons = document.querySelectorAll(".inspector-tabs .tab-btn");
const tabPanels = document.querySelectorAll(".inspector-body .tab-panel");

// Local/session storage keys scoped per signed-in user_id
const savedDraftPrefix = "expense-agent-draft";
const historyStoragePrefix = "expense-agent-history";
const themeStorageKey = "expense-agent-theme";
const maxBytes = 10 * 1024 * 1024;
let currentUser = null;

function userDraftKey() {
  return `${savedDraftPrefix}:${currentUser?.user_id ?? "anon"}`;
}
function userHistoryKey() {
  return `${historyStoragePrefix}:${currentUser?.user_id ?? "anon"}`;
}

const fields = [
  ["total", "Receipt total"],
  ["vendor", "Vendor"],
  ["receipt_date", "Receipt date"],
  ["reference_number", "Reference number"],
  ["employee_name", "Employee name"],
  ["payee_name", "Payee name"],
  ["expense_description", "Expense description"],
];
const sourceLabels = {
  embedded_text: "PDF text",
  gemini: "Gemini",
  groq: "Groq",
  mixed: "PDF text + vision",
  unreadable: "No readable fields",
};

const formatINR = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
const expenseFlowDebug = new URLSearchParams(location.search).get("debug") === "1";

let receiptId = null;
let previewUrl = null;
let pages = [];
let draft = null;
let conversationReceiptId = null;
let currentPolicyState = null;
let preClaimHistory = [];

// Theme initialization
function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  themeToggleBtn.textContent = theme === "dark" ? "Light mode" : "Dark mode";
  localStorage.setItem(themeStorageKey, theme);
}
applyTheme(localStorage.getItem(themeStorageKey) === "dark" ? "dark" : "light");

themeToggleBtn.addEventListener("click", () => {
  applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
});

// Sidebar & inspector drawers
openSidebarBtn?.addEventListener("click", () => sidebar.classList.add("is-open"));
closeSidebarBtn?.addEventListener("click", () => sidebar.classList.remove("is-open"));
toggleInspectorBtn?.addEventListener("click", () => {
  const collapsed = appShell.classList.toggle("inspector-collapsed");
  toggleInspectorBtn.setAttribute("aria-expanded", String(!collapsed));
});

function selectInspectorTab(tabId) {
  for (const btn of tabButtons) {
    const active = btn.id === tabId;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", String(active));
  }
  const targetPanelId = document.getElementById(tabId)?.getAttribute("aria-controls");
  for (const panel of tabPanels) {
    panel.hidden = panel.id !== targetPanelId;
  }
}
for (const btn of tabButtons) {
  btn.addEventListener("click", () => selectInspectorTab(btn.id));
}

function scrollThreadToBottom() {
  if (threadScroll) threadScroll.scrollTop = threadScroll.scrollHeight;
}

function syncEmptyState() {
  if (!emptyState) return;
  emptyState.hidden = conversation.children.length > 0;
}

function setAgentStatus(label, state = "idle") {
  if (!agentStatusPill) return;
  agentStatusPill.textContent = label;
  agentStatusPill.dataset.state = state;
}

function setStatus(message, state = "") {
  status.textContent = message;
  status.dataset.state = state;
}

let activePlanCard = null;

function renderAgentPlan(steps, title = "Agent plan") {
  if (!Array.isArray(steps) || !steps.length) return;
  if (!activePlanCard || !activePlanCard.el.isConnected) {
    const li = document.createElement("li");
    li.className = "message message-assistant";
    const card = document.createElement("div");
    card.className = "agent-plan-card";
    const header = document.createElement("div");
    header.className = "agent-plan-header";
    const titleEl = document.createElement("span");
    const countEl = document.createElement("span");
    countEl.className = "mono-badge";
    header.append(titleEl, countEl);
    const list = document.createElement("ol");
    list.className = "agent-plan-list";
    card.append(header, list);
    li.append(card);
    conversation.append(li);
    activePlanCard = { el: li, titleEl, countEl, list };
  }
  activePlanCard.titleEl.textContent = title;
  const doneCount = steps.filter((s) => s.status === "done").length;
  activePlanCard.countEl.textContent = `${doneCount}/${steps.length} steps`;
  activePlanCard.list.replaceChildren();
  for (const step of steps) {
    const row = document.createElement("li");
    row.className = "agent-plan-step";
    row.dataset.state = step.status || "pending";
    const dot = document.createElement("span");
    dot.className = "plan-dot";
    dot.setAttribute("aria-hidden", "true");
    const label = document.createElement("span");
    label.textContent = step.label || step.title || "";
    row.append(dot, label);
    activePlanCard.list.append(row);
  }
  syncEmptyState();
  scrollThreadToBottom();
}

function syncPipelineFromDraft(currentDraft, policyMeta = null) {
  if (!currentDraft) {
    activePlanCard = null;
    return;
  }
  if (policyMeta?.planSteps) {
    renderAgentPlan(policyMeta.planSteps, policyMeta.planTitle || "Dynamic agent plan");
  }
}

// Recent sessions list (Claude/Codex thread sidebar)
function readSessionHistory() {
  if (!currentUser) return [];
  try {
    return JSON.parse(localStorage.getItem(userHistoryKey()) || "[]");
  } catch {
    return [];
  }
}

function saveSessionHistory(currentDraft) {
  if (!currentDraft?.id || !currentUser) return;
  const titleParts = [
    currentDraft.category || "Expense claim",
    currentDraft.claimed_paise != null ? formatINR.format(currentDraft.claimed_paise / 100) : null,
  ].filter(Boolean);
  const entry = {
    id: currentDraft.id,
    title: titleParts.join(" · "),
    status: currentDraft.status,
    updatedAt: Date.now(),
  };
  const existing = readSessionHistory().filter((item) => item.id !== currentDraft.id);
  existing.unshift(entry);
  localStorage.setItem(userHistoryKey(), JSON.stringify(existing.slice(0, 12)));
  renderSessionHistory();
}

async function syncServerDraftHistory() {
  if (!currentUser) return;
  try {
    const response = await fetch("/claims/drafts");
    if (!response.ok) return;
    const rows = await response.json();
    if (!Array.isArray(rows) || !rows.length) {
      renderSessionHistory();
      return;
    }
    const mapped = rows.map((item) => {
      const titleParts = [
        item.category || "Expense claim",
        item.claimed_paise != null ? formatINR.format(item.claimed_paise / 100) : null,
      ].filter(Boolean);
      return {
        id: item.id,
        title: titleParts.join(" · "),
        status: `rev ${item.revision}`,
        updatedAt: item.updated_at ? Date.parse(item.updated_at) : Date.now(),
      };
    });
    localStorage.setItem(userHistoryKey(), JSON.stringify(mapped.slice(0, 12)));
    renderSessionHistory();
  } catch {
    renderSessionHistory();
  }
}

function renderSessionHistory() {
  if (!recentSessionsList) return;
  const items = readSessionHistory();
  recentSessionsList.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("li");
    empty.className = "session-empty";
    empty.textContent = "No recent sessions yet.";
    recentSessionsList.append(empty);
    return;
  }
  for (const item of items) {
    const li = document.createElement("li");
    li.className = "session-item" + (draft?.id === item.id ? " is-active" : "");
    const btn = document.createElement("button");
    btn.type = "button";
    const name = document.createElement("span");
    name.textContent = item.title;
    const meta = document.createElement("small");
    meta.textContent = (item.status || "draft").replaceAll("_", " ");
    btn.append(name, meta);
    btn.addEventListener("click", () => {
      sidebar.classList.remove("is-open");
      if (!manualPanel.hidden) modeButton.click();
      restoreDraft(item.id).catch((err) => setStatus(err.message, "error"));
    });
    li.append(btn);
    recentSessionsList.append(li);
  }
}
renderSessionHistory();

// Collapsible Agent Trace UI (Codex / Claude style)
let activeTrace = null;
let traceOwnerDraftId = null;
const traceGroups = [];

function createTraceElement(title) {
  const li = document.createElement("li");
  li.className = "message message-assistant";
  const details = document.createElement("details");
  details.className = "agent-trace";
  details.open = true;
  details.dataset.status = "running";

  const summary = document.createElement("summary");
  const spinner = document.createElement("span");
  spinner.className = "trace-spinner";
  spinner.setAttribute("aria-hidden", "true");
  const titleSpan = document.createElement("span");
  titleSpan.className = "trace-title";
  titleSpan.textContent = title;
  const metaSpan = document.createElement("span");
  metaSpan.className = "trace-meta";
  metaSpan.textContent = "running…";
  const chevron = document.createElement("span");
  chevron.className = "trace-chevron";
  chevron.textContent = "▸";
  summary.append(spinner, titleSpan, metaSpan, chevron);

  const stepsList = document.createElement("ul");
  stepsList.className = "trace-steps";
  details.append(summary, stepsList);
  li.append(details);

  return {
    el: li,
    details,
    titleSpan,
    metaSpan,
    stepsList,
    startedAt: performance.now(),
    stepCount: 0,
  };
}

function beginTrace(title = "Agent reasoning & tools") {
  if (activeTrace) endTrace("done");
  const trace = createTraceElement(title);
  activeTrace = trace;
  traceGroups.push(trace);
  conversation.append(trace.el);
  syncEmptyState();
  scrollThreadToBottom();
  return trace;
}

function addTraceStep(label, toolTag = null) {
  if (!activeTrace) beginTrace("Agent activity");
  activeTrace.stepCount += 1;
  const row = document.createElement("li");
  row.className = "trace-step";
  if (toolTag) {
    const tag = document.createElement("span");
    tag.className = "trace-tool-tag";
    tag.textContent = toolTag;
    row.append(tag);
  }
  const text = document.createElement("span");
  text.textContent = label;
  row.append(text);
  activeTrace.stepsList.append(row);
  activeTrace.metaSpan.textContent = `${activeTrace.stepCount} step${activeTrace.stepCount === 1 ? "" : "s"}`;
  scrollThreadToBottom();
}

function endTrace(statusValue = "done", finalTitle = null) {
  if (!activeTrace) return;
  const elapsed = ((performance.now() - activeTrace.startedAt) / 1000).toFixed(1);
  activeTrace.details.dataset.status = statusValue;
  if (finalTitle) activeTrace.titleSpan.textContent = finalTitle;
  activeTrace.metaSpan.textContent = `${activeTrace.stepCount} step${activeTrace.stepCount === 1 ? "" : "s"} · ${elapsed}s`;
  if (statusValue === "done") activeTrace.details.open = false;
  activeTrace = null;
}

function renderCheckCard(title, badgeText, badgeKind, bodyText) {
  const item = document.createElement("li");
  item.className = "message message-assistant";
  const card = document.createElement("div");
  card.className = "agent-card";
  const header = document.createElement("div");
  header.className = "agent-card-header";
  const strong = document.createElement("strong");
  strong.textContent = title;
  const badge = document.createElement("span");
  badge.className = `badge ${badgeKind}`;
  badge.textContent = badgeText;
  header.append(strong, badge);
  const body = document.createElement("p");
  body.textContent = bodyText;
  card.append(header, body);
  item.append(card);
  conversation.append(item);
  syncEmptyState();
  scrollThreadToBottom();
  return item;
}

function updateInspectorChecks(currentDraft, policyData = null) {
  if (policyData !== undefined && policyData !== null) currentPolicyState = policyData;
  if (!checksInspector) return;
  checksInspector.replaceChildren();

  if (!currentDraft && !currentPolicyState) {
    const empty = document.createElement("p");
    empty.className = "empty-results";
    empty.textContent = "Amount reconciliation, duplicate lookup, and branch budget checks will appear here as the agent runs.";
    checksInspector.append(empty);
    return;
  }

  const addRow = (title, badgeLabel, kind, text, kv = "") => {
    const row = document.createElement("div");
    row.className = "check-row";
    const top = document.createElement("div");
    top.className = "check-row-top";
    const heading = document.createElement("span");
    heading.textContent = title;
    const badge = document.createElement("span");
    badge.className = `badge ${kind}`;
    badge.textContent = badgeLabel;
    top.append(heading, badge);
    const p = document.createElement("p");
    p.textContent = text;
    row.append(top, p);
    if (kv) {
      const meta = document.createElement("div");
      meta.className = "check-kv";
      meta.textContent = kv;
      row.append(meta);
    }
    checksInspector.append(row);
  };

  if (currentDraft?.amount_check) {
    const amt = currentDraft.amount_check;
    const kind = amt.status === "matches" ? "ok" : amt.status === "mismatch" ? "err" : "warn";
    const receiptAmt = amt.receipt_paise != null ? formatINR.format(amt.receipt_paise / 100) : "Unclear";
    addRow(
      "Amount check",
      amt.status.replaceAll("_", " "),
      kind,
      amt.message,
      `Claimed: ${formatINR.format(amt.claimed_paise / 100)} · Receipt: ${receiptAmt}`,
    );
  }

  if (currentPolicyState?.inputs) {
    const inp = currentPolicyState.inputs;
    addRow(
      "Resolved policy inputs",
      "catalog",
      "",
      "Inputs bound to MCP catalog before policy evaluation.",
      `expense_id=${inp.expense_id ?? "—"} · branch_id=${inp.branch_id ?? "—"} · date=${inp.receipt_date ?? "—"}`,
    );
  }

  const res = currentPolicyState?.result;
  if (res) {
    addRow(
      "Vendor & policy rule",
      res.status.replaceAll("_", " "),
      res.status === "passed" ? "ok" : res.status === "needs_correction" ? "warn" : "",
      res.message,
      res.expense_name ? `${res.expense_group || ""} · ${res.expense_name}` : "",
    );
    if (res.duplicate) {
      const dupKind = res.duplicate.status === "clear" ? "ok" : res.duplicate.status === "exact_match" ? "err" : "warn";
      addRow("Duplicate check (MCP)", res.duplicate.status.replaceAll("_", " "), dupKind, res.duplicate.message);
    }
    if (res.budget) {
      const budKind = res.budget.status === "within_budget" ? "ok" : "warn";
      addRow("Branch budget (MCP)", res.budget.status.replaceAll("_", " "), budKind, res.budget.message);
    }
  }
}

window.agentUI = {
  beginTrace,
  addTraceStep,
  endTrace,
  renderCheckCard,
  updateInspectorChecks,
  syncPipelineFromDraft,
  renderAgentPlan,
  setAgentStatus,
  selectInspectorTab,
  scrollThreadToBottom,
  autoResizeTextarea,
  getCurrentUser() {
    return currentUser;
  },
  getActiveBranchId() {
    return currentUser?.selected_branch_id ?? currentUser?.default_branch_id ?? null;
  },
  replaySessionTraces() {
    for (const trace of traceGroups) {
      if (!trace.el.isConnected) conversation.append(trace.el);
    }
    syncEmptyState();
    scrollThreadToBottom();
  },
};

// Populates the "Extracted" inspector tab with OCR fields & quote evidence for the selected receipt page
function showPage(index) {
  const page = pages[index];
  sourceLabel.textContent = sourceLabels[page.source];
  sourceLabel.hidden = false;
  fieldList.replaceChildren();

  const entries = fields.filter(([key]) => page[key]).map(([key, label]) => [label, page[key]]);
  for (const field of page.additional_fields ?? []) entries.push([field.label, field]);
  for (const [label, field] of entries) {
    const row = document.createElement("div");
    row.className = "field";
    const title = document.createElement("dt");
    title.textContent = label;
    const value = document.createElement("dd");
    value.textContent = field?.value ?? field?.total_as_written ?? "Not found";
    if (field) {
      const evidence = document.createElement("small");
      evidence.textContent = `Page ${page.page_number} · "${field.evidence}"`;
      value.append(evidence);
    } else {
      value.className = "missing";
    }
    row.append(title, value);
    fieldList.append(row);
  }
}

// Renders a local preview (PDF iframe or image) in the "Receipt" inspector tab before/after upload
async function showPreview(file, input = fileInput) {
  const header = new Uint8Array(await file.slice(0, 8).arrayBuffer());
  if (input && input.files && input.files.length && input.files[0] !== file) return;
  const isPdf = String.fromCharCode(...header.slice(0, 5)) === "%PDF-";
  const type = isPdf ? "application/pdf" : header[0] === 255 ? "image/jpeg" : "image/png";
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = URL.createObjectURL(new Blob([file], { type }));
  const documentPreview = document.createElement(isPdf ? "iframe" : "img");
  if (isPdf) documentPreview.title = "Uploaded receipt PDF";
  else documentPreview.alt = "Uploaded receipt image";
  documentPreview.src = previewUrl;
  preview.replaceChildren(documentPreview);
  openPreview.href = previewUrl;
  openPreview.hidden = false;
}

// Shared JSON POST helper: handles 401 session expiry (re-shows login) and throws readable HTTP errors
async function post(url, body, headers) {
  const response = await fetch(url, { method: "POST", body, headers });
  const payload = await response.json().catch(() => null);
  if (response.status === 401 && !url.startsWith("/auth/")) {
    showLoginScreen("Your session expired. Please sign in again.");
  }
  if (!response.ok) {
    const detail = payload?.detail;
    const fallback = response.status >= 500
      ? "The server couldn't finish this step. Reopen the draft to check what was saved before trying again."
      : "The request couldn't be processed. Check your reply and try again.";
    const error = new Error(typeof detail === "string" ? detail : fallback);
    error.status = response.status;
    throw error;
  }
  return payload;
}

fileInput.addEventListener("change", () => {
  receiptId = null;
  pages = [];
  results.hidden = true;
  emptyResults.hidden = false;
  sourceLabel.hidden = true;
  openPreview.hidden = true;
  openPreview.removeAttribute("href");
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = null;
  const placeholder = document.createElement("p");
  placeholder.textContent = "Your receipt preview will appear here.";
  preview.replaceChildren(placeholder);
  setStatus("");
  extractButton.textContent = "Upload and check";
  const file = fileInput.files[0];
  if (file && file.size <= maxBytes) {
    showPreview(file, fileInput).catch(() => {
      placeholder.textContent = "Preview unavailable. You can still try extraction.";
    });
  }
});

pageSelect.addEventListener("change", () => showPage(Number(pageSelect.value)));

// Manual-mode form submit: uploads receipt (POST /receipts) and checks amount (POST /receipts/{id}/review)
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const file = fileInput.files[0];
  if (!file) return;
  if (file.size === 0 || file.size > maxBytes) {
    setStatus(file.size === 0 ? "The receipt file is empty." : "Choose a file of 10 MiB or less.", "error");
    return;
  }

  const formValues = new FormData(form);
  const claim = {
    claimed_amount: formValues.get("claimed_amount"),
    category: formValues.get("category"),
    description: formValues.get("description"),
  };
  const inputs = form.querySelectorAll("input, select");
  for (const input of inputs) input.disabled = true;
  results.hidden = true;
  sourceLabel.hidden = true;
  emptyResults.hidden = false;
  extractButton.disabled = true;
  setAgentStatus("Checking…", "working");
  try {
    if (!receiptId) {
      setStatus("Uploading receipt…");
      const data = new FormData();
      data.append("file", file);
      receiptId = (await post("/receipts", data)).receipt_id;
    }
    setStatus("Reading receipt…");
    const review = await post(
      `/receipts/${encodeURIComponent(receiptId)}/review`,
      JSON.stringify(claim),
      { "Content-Type": "application/json" }
    );
    pages = review.pages;
    pageSelect.replaceChildren(...pages.map(
      (page, index) => new Option(`Page ${page.page_number}`, index)
    ));
    pageControl.hidden = pages.length < 2;
    const firstReadable = pages.findIndex((page) => page.source !== "unreadable");
    if (pages.length) {
      pageSelect.selectedIndex = Math.max(0, firstReadable);
      showPage(pageSelect.selectedIndex);
      results.hidden = false;
      emptyResults.hidden = true;
      selectInspectorTab("tab-extracted");
    }
    const check = review.amount_check;
    updateInspectorChecks({ amount_check: check }, null);
    if (check.status === "mismatch") {
      const inr = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
      setStatus(
        `You claimed ${inr.format(check.claimed_paise / 100)}. The receipt shows ${inr.format(check.receipt_paise / 100)}. Check the claimed amount against the original.`,
        "mismatch"
      );
      setAgentStatus("Mismatch", "attention");
    } else {
      setStatus(check.message, check.status === "matches" ? "match" : "review");
      setAgentStatus(check.status === "matches" ? "Matched" : "Needs review", check.status === "matches" ? "ready" : "attention");
    }
  } catch (error) {
    setStatus(error instanceof TypeError ? "Could not reach the server. Try again." : error.message, "error");
    setAgentStatus("Error", "error");
  } finally {
    for (const input of inputs) input.disabled = false;
    extractButton.disabled = false;
    extractButton.textContent = receiptId ? "Check again" : "Upload and check";
  }
});

function appendInlineMarkdown(parent, text) {
  const tokenRe = /`([^`\n]+)`|\*\*([^*\n]+(?:\*[^*\n]+)*)\*\*|\*([^*\s](?:[^*\n]*[^*\s])?)\*/g;
  let lastIndex = 0;
  let match;
  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIndex) {
      parent.append(document.createTextNode(text.slice(lastIndex, match.index)));
    }
    if (match[1] !== undefined) {
      const code = document.createElement("code");
      code.textContent = match[1];
      parent.append(code);
    } else if (match[2] !== undefined) {
      const strong = document.createElement("strong");
      appendInlineMarkdown(strong, match[2]);
      parent.append(strong);
    } else if (match[3] !== undefined) {
      const em = document.createElement("em");
      appendInlineMarkdown(em, match[3]);
      parent.append(em);
    }
    lastIndex = tokenRe.lastIndex;
  }
  if (lastIndex < text.length) {
    parent.append(document.createTextNode(text.slice(lastIndex)));
  }
}

function renderAssistantContent(text) {
  const container = document.createElement("div");
  container.className = "message-body";
  const lines = String(text ?? "").replace(/\r\n?/g, "\n").split("\n");
  let activeList = null;
  let activeListTag = null;
  let paragraph = null;

  const flushParagraph = () => {
    paragraph = null;
  };
  const flushList = () => {
    activeList = null;
    activeListTag = null;
  };

  for (const rawLine of lines) {
    const trimmed = rawLine.trim();
    if (!trimmed) {
      flushParagraph();
      flushList();
      continue;
    }

    const headingMatch = trimmed.match(/^#{1,6}\s+(.+)$/);
    if (headingMatch) {
      flushParagraph();
      flushList();
      const h = document.createElement("p");
      h.className = "msg-heading";
      const strong = document.createElement("strong");
      appendInlineMarkdown(strong, headingMatch[1]);
      h.append(strong);
      container.append(h);
      continue;
    }

    const bulletMatch = rawLine.match(/^\s*[-*•]\s+(.+)$/);
    const orderedMatch = rawLine.match(/^\s*\d+\.\s+(.+)$/);
    if (bulletMatch || orderedMatch) {
      flushParagraph();
      const tag = bulletMatch ? "ul" : "ol";
      if (!activeList || activeListTag !== tag) {
        activeList = document.createElement(tag);
        activeListTag = tag;
        container.append(activeList);
      }
      const li = document.createElement("li");
      appendInlineMarkdown(li, (bulletMatch || orderedMatch)[1]);
      activeList.append(li);
      continue;
    }

    flushList();
    if (!paragraph) {
      paragraph = document.createElement("p");
      container.append(paragraph);
    } else {
      paragraph.append(document.createElement("br"));
    }
    appendInlineMarkdown(paragraph, trimmed);
  }

  return container;
}

// Appends one user ("You") or assistant ("Expense Agent") message bubble to the chat thread
function chatLine(role, content) {
  const item = document.createElement("li");
  item.className = "message message-" + role;
  const header = document.createElement("div");
  header.className = "message-role";
  if (role === "assistant") {
    const avatar = document.createElement("span");
    avatar.className = "role-avatar";
    avatar.textContent = "₹";
    avatar.setAttribute("aria-hidden", "true");
    header.append(avatar);
  }
  const speaker = document.createElement("span");
  speaker.textContent = role === "employee" ? "You" : "Expense Agent";
  header.append(speaker);
  let body;
  if (role === "assistant") {
    body = renderAssistantContent(content);
  } else {
    body = document.createElement("p");
    body.textContent = content;
  }
  item.append(header, body);
  conversation.append(item);
  syncEmptyState();
  scrollThreadToBottom();
  return item;
}

function addActivity(message) {
  const tag = message.toLowerCase().includes("receipt")
    ? "vision.extract"
    : message.toLowerCase().includes("interpreting")
      ? "llm.parse_intent"
      : message.toLowerCase().includes("policy")
        ? "mcp.policy"
        : "workflow";
  if (!activeTrace) beginTrace("Agent workflow execution");
  addTraceStep(message, tag);
  return activeTrace.el;
}

async function streamUnifiedTurn(payload) { // Send one chat turn to the agent and read its streamed reply
<<<<<<< Updated upstream
  const response = await fetch("/agent/turn/stream", { // API call to the agent endpoint
=======
  const response = await fetch("/agent/turn/stream", { // API call to main.py:unified_agent_turn()
>>>>>>> Stashed changes
    method: "POST", // Use POST
    headers: { "Content-Type": "application/json" }, // Tell the server the body is JSON
    body: JSON.stringify(payload), // Convert the payload object to a JSON string
  }); // End of request
  if (!response.ok) { // If the server returned an error status...
    if (response.status === 401) showLoginScreen("Your session expired. Please sign in again."); // ...on 401 (not logged in), show the login screen
    const body = await response.json().catch(() => null); // ...try to read the error body
    throw new Error(typeof body?.detail === "string" ? body.detail : `Request failed (HTTP ${response.status}).`); // ...throw the server's message, or a generic HTTP one
  } // End of error-status check
  if (!response.body) throw new Error("The agent stream is unavailable."); // Stop if there is no stream to read

  beginTrace("Agent thinking & tools"); // Start the activity trace in the chat
  let pending = ""; // Holds text that isn't a complete line yet
  try { // Start reading; errors jump to catch
    for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) { // Read the response chunk by chunk, decoded as text
      pending += chunk; // Add the new chunk to the buffer
      const lines = pending.split("\n"); // Split the buffer into lines (one JSON event per line)
      pending = lines.pop(); // Keep the last, possibly incomplete, line for next time
      for (const line of lines) { // Handle each complete line
        if (!line) continue; // Skip empty lines
        const event = JSON.parse(line); // Parse the line into an event object
        if (event.type === "plan") renderAgentPlan(event.steps, event.title || "Agent plan"); // "plan": show the agent's planned steps
        if (event.type === "thought") addTraceStep(event.message, "agent.plan"); // "thought": add it to the trace
        if (event.type === "tool_call") addTraceStep(event.message || `Calling ${event.tool}`, event.tool || "tool"); // "tool_call": show which tool is being called
        if (event.type === "tool_result") addTraceStep(event.message || `${event.tool} completed`, event.tool ? `${event.tool}:done` : "tool.result"); // "tool_result": show that the tool finished
        if (event.type === "reflection") addTraceStep(event.message, "guardrail.reflect"); // "reflection": show a guardrail warning
        if (event.type === "result") { // "result": the final answer
          endTrace("done", event.turn?.needs_receipt ? "Receipt needed" : "Turn complete"); // Mark the trace as done
          return event.turn; // Return the answer to the submit handler
        } // End of result case
        if (event.type === "error") { // "error": the server failed mid-stream
          addTraceStep(event.message, "error"); // Show the error in the trace
          endTrace("error", "Step failed"); // Mark the trace as failed
          const error = new Error(event.message); // Create an Error object
          error.status = event.status; // Attach the status code (e.g. 409)
          throw error; // Throw it to the catch below
        } // End of error case
      } // End of line loop
    } // End of chunk loop
    throw new Error("The connection ended before the agent replied. Try again."); // Stream ended without a result or error
  } catch (err) { // Handle any failure while reading
    if (activeTrace) endTrace("error", "Stream interrupted"); // Close the trace if it is still open
    throw err; // Pass the error on to the caller
  } // End of try/catch
} // End of function

function setAttachmentChip(label) {
  if (!label) {
    attachedReceipt.textContent = "";
    composerAttachments.hidden = true;
    return;
  }
  attachedReceipt.textContent = label;
  composerAttachments.hidden = false;
  clearAttachmentBtn.hidden = Boolean(draft);
}

// Updates header title, draft badge, attachment chip, sidebar history, and extracted-fields tab for a draft
function syncDraftChrome(updatedDraft) {
  if (traceOwnerDraftId && traceOwnerDraftId !== updatedDraft.id) {
    traceGroups.length = 0;
  }
  traceOwnerDraftId = updatedDraft.id;
  draft = updatedDraft;

  conversationReceiptId = draft.receipt_id;
  if (currentUser) sessionStorage.setItem(userDraftKey(), draft.id);
  attachButton.title = "Replace receipt";
  attachButton.setAttribute("aria-label", attachButton.title);
  attachButton.querySelector(".attach-label").textContent = "Replace receipt";
  setAttachmentChip("Receipt attached");
  sendButton.textContent = "Send reply";
  messageInput.value = "";
  autoResizeTextarea();
  messageInput.placeholder = "Reply to the agent or ask a question…";

  const titleLabel = [
    draft.category || "Expense Claim",
    draft.claimed_paise === null ? null : formatINR.format(draft.claimed_paise / 100),
  ].filter(Boolean).join(" · ");
  threadTitle.textContent = titleLabel;
  draftSummary.textContent = `Draft ${draft.id.slice(0, 8)} · rev ${draft.revision}`;
  draftSummary.hidden = false;
  revisionBadge.textContent = `rev ${draft.revision}`;
  revisionBadge.hidden = false;

  saveSessionHistory(draft);

  pages = draft.pages;
  pageSelect.replaceChildren(...pages.map((page, index) => new Option(`Page ${page.page_number}`, index)));
  pageControl.hidden = pages.length < 2;
  results.hidden = !pages.length;
  emptyResults.hidden = Boolean(pages.length);
  sourceLabel.hidden = !pages.length;
  if (pages.length) {
    pageSelect.selectedIndex = Math.max(0, pages.findIndex((page) => page.source !== "unreadable"));
    showPage(pageSelect.selectedIndex);
    selectInspectorTab("tab-extracted");
  }
  if (!previewUrl) {
    const savedReceipt = "/claims/drafts/" + encodeURIComponent(draft.id) + "/receipt?revision=" + draft.revision;
    openPreview.href = savedReceipt;
    openPreview.hidden = false;
    preview.textContent = "Open the saved receipt link above to inspect the original file.";
  }
}

// Renders a loaded draft in the UI and notifies policy.js ("expense:draft") to restore its thread & buttons
function showDraft(updatedDraft) {
  currentPolicyState = null;
  syncDraftChrome(updatedDraft);

  const statusMap = {
    awaiting_details: ["Needs details", "attention"],
    needs_correction: ["Needs fix", "attention"],
    needs_review: ["Needs review", "attention"],
    ready_for_policy: ["Ready for policy", "ready"],
  };
  const [statusLabel, pillState] = statusMap[draft.status] || ["Draft", "idle"];
  setAgentStatus(statusLabel, pillState);

  conversation.replaceChildren();
  for (const message of draft.messages) chatLine(message.role, message.content);
  syncEmptyState();
  updateInspectorChecks(draft, null);
  document.dispatchEvent(new CustomEvent("expense:draft", { detail: draft }));
}

function resetPreview() {
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = null;
  openPreview.hidden = true;
  openPreview.removeAttribute("href");
  const placeholder = document.createElement("p");
  placeholder.textContent = "Your receipt preview will appear here.";
  preview.replaceChildren(placeholder);
}

// Clears active draft state and resets the workspace for a fresh claim conversation
function startAnotherDraft() {
  draft = null;
  currentPolicyState = null;
  preClaimHistory = [];
  activeTrace = null;
  traceOwnerDraftId = null;
  traceGroups.length = 0;
  document.dispatchEvent(new CustomEvent("expense:draft", { detail: null }));
  conversationReceiptId = null;
  if (currentUser) sessionStorage.removeItem(userDraftKey());
  conversationForm.reset();
  autoResizeTextarea();
  attachButton.title = "Attach receipt";
  attachButton.setAttribute("aria-label", attachButton.title);
  attachButton.querySelector(".attach-label").textContent = "Attach receipt";
  setAttachmentChip("");
  sendButton.textContent = "Start claim";
  messageInput.placeholder = "Describe your expense (e.g., Raise a travel expense for ₹1,850) or drop a receipt…";
  threadTitle.textContent = "New Expense Claim";
  draftSummary.hidden = true;
  revisionBadge.hidden = true;
  setAgentStatus("Ready", "idle");
  syncPipelineFromDraft(null);
  renderSessionHistory();
  conversation.replaceChildren();
  syncEmptyState();
  updateInspectorChecks(null, null);
  results.hidden = true;
  emptyResults.hidden = false;
  sourceLabel.hidden = true;
  resetPreview();
  setStatus("");
}

modeButton.addEventListener("click", () => {
  const manual = manualPanel.hidden;
  manualPanel.hidden = !manual;
  conversationPanel.hidden = manual;
  modeButton.textContent = manual ? "Switch to Agent Workspace" : "Enter details manually";
  threadTitle.textContent = manual ? "Manual Receipt Verification" : (draft ? threadTitle.textContent : "New Expense Claim");
  results.hidden = true;
  emptyResults.hidden = false;
  sourceLabel.hidden = true;
  resetPreview();
  setStatus("");
  if (!manual && draft) showDraft(draft);
});

function attachSelectedFile(selected) {
  if (!selected) return;
  conversationReceiptId = null;
  resetPreview();
  setAttachmentChip(selected.name);
  if (selected.size <= maxBytes) {
    showPreview(selected, null).then(() => selectInspectorTab("tab-receipt")).catch(() => {
      preview.textContent = "Preview unavailable.";
    });
  }
}

conversationFile.addEventListener("change", () => {
  attachSelectedFile(conversationFile.files[0]);
});
clearAttachmentBtn?.addEventListener("click", () => {
  if (draft) return;
  conversationFile.value = "";
  conversationReceiptId = null;
  setAttachmentChip("");
  resetPreview();
});
newClaimButton.addEventListener("click", () => {
  sidebar.classList.remove("is-open");
  if (!manualPanel.hidden) modeButton.click();
  startAnotherDraft();
});

// Fetches an existing draft from GET /claims/drafts/{id} (called on refresh or when clicking a sidebar session)
async function restoreDraft(id) {
  setAgentStatus("Loading…", "working");
  const response = await fetch(`/claims/drafts/${encodeURIComponent(id)}`);
  if (response.status === 401) {
    showLoginScreen("Please sign in to view your saved draft.");
    return;
  }
  if (response.ok) {
    showDraft(await response.json());
  } else if (response.status === 404) {
    if (currentUser) sessionStorage.removeItem(userDraftKey());
    setAgentStatus("Ready", "idle");
    setStatus("This draft could not be found. Start a new claim.", "error");
  } else {
    setAgentStatus("Error", "error");
    throw new Error("Could not load the saved draft. Refresh to retry.");
  }
}

// Starter prompt chips
document.querySelectorAll("#starter-chips .prompt-chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    messageInput.value = chip.dataset.prompt || "";
    autoResizeTextarea();
    messageInput.focus();
  });
});

// Auto-resize textarea & Enter-to-send
function autoResizeTextarea() {
  messageInput.style.height = "auto";
  messageInput.style.height = Math.min(messageInput.scrollHeight, 180) + "px";
}
messageInput.addEventListener("input", autoResizeTextarea);
messageInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    conversationForm.requestSubmit();
  }
});

// Drag & drop receipt onto composer
if (composerDropzone) {
  ["dragenter", "dragover"].forEach((evt) => {
    composerDropzone.addEventListener(evt, (e) => {
      e.preventDefault();
      composerDropzone.classList.add("is-dragover");
    });
  });
  ["dragleave", "drop"].forEach((evt) => {
    composerDropzone.addEventListener(evt, (e) => {
      e.preventDefault();
      composerDropzone.classList.remove("is-dragover");
    });
  });
  composerDropzone.addEventListener("drop", async (e) => {
    const file = e.dataTransfer?.files?.[0];
    if (!file) return;
    if (draft) {
      await handleReplacementUpload(file);
    } else {
      const dt = new DataTransfer();
      dt.items.add(file);
      conversationFile.files = dt.files;
      attachSelectedFile(file);
    }
  });
}

<<<<<<< Updated upstream
conversationForm.addEventListener("submit", async (event) => { // Run this when the claim form is submitted (button click or Enter)
  event.preventDefault(); // Stop the browser from reloading the page
  const message = messageInput.value.trim(); // Read the typed message and trim extra spaces
  if (expenseFlowDebug) debugger; // Pause in the debugger if debug mode is on
=======
conversationForm.addEventListener("submit", async (event) => { // Run this when "Start claim" / "Send reply" is clicked or Enter is pressed
  event.preventDefault(); // Stop the browser from reloading the page
  const message = messageInput.value.trim(); // Read the typed message and trim extra spaces
  if (expenseFlowDebug) debugger; // Pause in the debugger if ?debug=1 is in the URL
>>>>>>> Stashed changes
  if (!message) { // If the message is empty...
    setStatus("Enter a message about your claim.", "error"); // ...show an error
    return; // ...and stop here
  } // End of empty-message check
  sendButton.disabled = conversationFile.disabled = messageInput.disabled = true; // Lock send button, file input and text box to prevent double submit
  modeButton.disabled = newClaimButton.disabled = attachButton.disabled = true; // Lock the mode, new-claim and attach buttons too
  setAgentStatus("Thinking…", "working"); // Show "Thinking…" in the status pill
  try { // Start the main flow; errors jump to catch
<<<<<<< Updated upstream
    if (await handlePolicyReply(message)) return; // If the app is awaiting a claim-creation answer, handle it there and stop
=======
    if (await handlePolicyReply(message)) return; // If policy.js is waiting for a line-item answer, handle it there and stop
>>>>>>> Stashed changes
    chatLine("employee", message); // Show the user's message in the chat
    messageInput.value = ""; // Clear the text box
    autoResizeTextarea(); // Shrink the text box back to its normal size
    setStatus(""); // Clear any old status message

    if (!draft && !conversationReceiptId && conversationFile.files[0]) { // Only for a new claim with a file attached that isn't uploaded yet
      const selected = conversationFile.files[0]; // Get the attached file
      if (selected.size === 0 || selected.size > maxBytes) { // If the file is empty or too large...
        setStatus("Attach a receipt file (PDF, PNG, or JPEG up to 10 MiB) before starting.", "error"); // ...show an error
        setAgentStatus("Needs receipt", "attention"); // ...mark that a receipt is needed
        return; // ...and stop here
      } // End of file-size check
      beginTrace("Uploading receipt"); // Start an activity trace in the chat
      addTraceStep(`Uploading ${selected.name}`, "upload.receipt"); // Add an "Uploading <file>" step to it
      const data = new FormData(); // Create a multipart form body
      data.append("file", selected); // Put the file into it
<<<<<<< Updated upstream
      conversationReceiptId = (await post("/receipts", data)).receipt_id; // API CALL 1: upload the file and keep the returned receipt ID
=======
      conversationReceiptId = (await post("/receipts", data)).receipt_id; // API CALL 1: upload the file to main.py:/receipts and keep the returned receipt_id
>>>>>>> Stashed changes
      endTrace("done", "Receipt uploaded"); // Mark the upload trace as done
      if (expenseFlowDebug) debugger; // Pause in the debugger to inspect the receipt ID
    } // End of upload block

<<<<<<< Updated upstream
    const turn = await streamUnifiedTurn({ // API CALL 2: send the turn to /agent/turn/stream and wait for the result
=======
    const turn = await streamUnifiedTurn({ // API CALL 2: send the turn to main.py:/agent/turn/stream and wait for the result
>>>>>>> Stashed changes
      message, // The user's message
      draft_id: draft?.id || null, // Existing claim draft ID, if any
      receipt_id: draft ? null : conversationReceiptId, // Receipt ID, only when there is no draft yet
      revision: draft?.revision ?? null, // Draft version, so the server can detect stale edits
      history: draft ? [] : preClaimHistory, // Earlier chat, only needed before a draft exists
    }); // End of request payload

    if (turn.draft) { // If the server returned a claim draft...
      preClaimHistory = []; // ...drop the pre-claim chat history
      syncDraftChrome(turn.draft); // ...update the title, summary and buttons for the draft
      updateInspectorChecks(turn.draft, { inputs: turn.inputs || {}, result: turn.policy_review || null }); // ...update the checks panel with policy results
<<<<<<< Updated upstream
      document.dispatchEvent(new CustomEvent("expense:turn", { detail: turn })); // ...notify policy.js to render the assistant's reply
=======
      document.dispatchEvent(new CustomEvent("expense:turn", { detail: turn })); // ...notify policy.js to render the assistant's reply and checkpoint buttons
>>>>>>> Stashed changes
    } else { // Otherwise (plain chat, no draft yet)...
      chatLine("assistant", turn.reply); // ...show the assistant's reply
      preClaimHistory.push({ role: "employee", content: message }, { role: "assistant", content: turn.reply }); // ...remember this question and answer
      preClaimHistory = preClaimHistory.slice(-10); // ...keep only the last 10 history entries
      setAgentStatus(turn.needs_receipt ? "Needs receipt" : "Ready", turn.needs_receipt ? "attention" : "idle"); // ...show "Needs receipt" or "Ready"
    } // End of draft/no-draft branch
    setStatus(""); // Clear the status message
  } catch (error) { // Handle any error from the steps above
    if (error.status === 409 && draft) { // 409 means the draft changed on the server
      try { // Try to recover
        await restoreDraft(draft.id); // Reload the latest draft
        messageInput.value = message; // Put the user's message back in the box
        autoResizeTextarea(); // Resize the box to fit it
        setStatus("The draft changed. Review the latest reply before submitting again.", "review"); // Ask the user to review and resend
      } catch (refreshError) { // If reloading also fails...
        setStatus(refreshError.message, "error"); // ...show that error
      } // End of recovery attempt
    } else { // Any other error...
      setStatus(error instanceof TypeError ? "Could not reach the server. Try again." : error.message, "error"); // ...show it (TypeError means the server was unreachable)
      setAgentStatus("Error", "error"); // ...and set the status pill to "Error"
    } // End of error handling
  } finally { // Always runs, on success, error or early return
    sendButton.disabled = conversationFile.disabled = messageInput.disabled = false; // Unlock send button, file input and text box
    modeButton.disabled = newClaimButton.disabled = attachButton.disabled = false; // Unlock the mode, new-claim and attach buttons
  } // End of try/catch/finally
}); // End of submit handler

function showLoginScreen(errorMessage = "") {
  currentUser = null;
  appShell.hidden = true;
  authScreen.hidden = false;
  userCard.hidden = true;
  if (errorMessage) {
    loginError.textContent = errorMessage;
    loginError.hidden = false;
  } else {
    loginError.hidden = true;
  }
  loginUsername?.focus();
}

// Populates the sidebar branch pill (for 1-branch users) or dropdown (for multi/all-branch users)
async function populateBranchSelector(user) {
  if (user.branch_scope === "single" && user.branches.length === 1) {
    const b = user.branches[0];
    userBranchPill.textContent = b.code ? `${b.name} (${b.code})` : b.name;
    userBranchPill.hidden = false;
    activeBranchSelect.hidden = true;
    return;
  }

  userBranchPill.hidden = true;
  activeBranchSelect.hidden = false;
  let branches = user.branches || [];
  if (user.branch_scope === "all") {
    try {
      const optRes = await fetch("/claims/policy-options");
      if (optRes.ok) {
        const opts = await optRes.json();
        branches = opts.branches || [];
      }
    } catch {
      branches = [];
    }
  }
  activeBranchSelect.replaceChildren(new Option("Ask per claim / auto-detect", ""));
  for (const b of branches) {
    activeBranchSelect.append(new Option(b.code ? `${b.name} (${b.code})` : b.name, String(b.id)));
  }
  const activeId = user.selected_branch_id ?? user.default_branch_id;
  activeBranchSelect.value = activeId ? String(activeId) : "";
}

// Switches UI from login screen to workspace and loads the user's drafts & saved session
async function applyAuthenticatedUser(user) {
  currentUser = user;
  authScreen.hidden = true;
  appShell.hidden = false;
  userCard.hidden = false;
  userFullName.textContent = user.full_name || user.user_name;
  userRoleBadge.textContent = user.role_name;
  userMeta.textContent = [user.employee_code, user.email || user.user_name].filter(Boolean).join(" · ");
  tempPasswordNote.hidden = !user.is_temporary_password;
  await populateBranchSelector(user);
  await syncServerDraftHistory();
  const savedDraftId = sessionStorage.getItem(userDraftKey());
  if (savedDraftId) {
    sendButton.disabled = modeButton.disabled = true;
    restoreDraft(savedDraftId)
      .catch((error) => setStatus(error.message, "error"))
      .finally(() => { sendButton.disabled = modeButton.disabled = false; });
  } else {
    startAnotherDraft();
  }
}

// Handles login form submit -> POST /auth/login -> sets HttpOnly session cookie on server
loginForm?.addEventListener("submit", async (event) => {
  event.preventDefault();
  loginError.hidden = true;
  loginSubmit.disabled = true;
  try {
    const user = await post(
      "/auth/login",
      JSON.stringify({ username: loginUsername.value.trim(), password: loginPassword.value }),
      { "Content-Type": "application/json" },
    );
    loginPassword.value = "";
    await applyAuthenticatedUser(user);
  } catch (err) {
    loginError.textContent = err.message;
    loginError.hidden = false;
  } finally {
    loginSubmit.disabled = false;
  }
});

logoutBtn?.addEventListener("click", async () => {
  try {
    await post("/auth/logout", "", {});
  } finally {
    startAnotherDraft();
    showLoginScreen();
  }
});

activeBranchSelect?.addEventListener("change", async () => {
  const val = activeBranchSelect.value ? Number(activeBranchSelect.value) : null;
  try {
    const updated = await post(
      "/auth/active-branch",
      JSON.stringify({ branch_id: val }),
      { "Content-Type": "application/json" },
    );
    currentUser = updated;
  } catch (err) {
    setStatus(err.message, "error");
    await populateBranchSelector(currentUser);
  }
});

// Startup check on page load: checks GET /auth/me to see if the user already has a valid cookie
(async function bootstrapAuth() {
  try {
    const response = await fetch("/auth/me");
    if (!response.ok) {
      showLoginScreen();
      return;
    }
    const user = await response.json();
    await applyAuthenticatedUser(user);
  } catch {
    showLoginScreen("Could not reach the server to verify your session.");
  }
})();

// Uploads a new receipt to replace the current draft's file (POST /claims/drafts/{id}/receipt)
async function handleReplacementUpload(selected) {
  if (!selected || !draft) return;
  const current = draft;
  const data = new FormData();
  data.append("file", selected);
  data.append("revision", current.revision);
  attachButton.disabled = sendButton.disabled = newClaimButton.disabled = modeButton.disabled = true;
  setAgentStatus("Replacing…", "working");
  beginTrace("Replacing receipt & re-extracting");
  addTraceStep(`Uploading replacement: ${selected.name}`, "receipt.replace");
  try {
    const updated = await post("/claims/drafts/" + encodeURIComponent(current.id) + "/receipt", data);
    endTrace("done", "Receipt replaced");
    resetPreview();
    showDraft(updated);
    setStatus("");
  } catch (error) {
    endTrace("error", "Replacement failed");
    chatLine("assistant", error.message);
    setAgentStatus("Error", "error");
  } finally {
    attachButton.disabled = sendButton.disabled = newClaimButton.disabled = modeButton.disabled = false;
  }
}

attachButton.addEventListener("click", () => (draft ? replacementFile : conversationFile).click());
replacementFile.addEventListener("change", async () => {
  const selected = replacementFile.files[0];
  replacementFile.value = "";
  await handleReplacementUpload(selected);
});
