const byId = (id) => document.getElementById(id);

const appShell = byId("app-shell");
const authScreen = byId("auth-screen");
const loginForm = byId("login-form");
const loginUsername = byId("login-username");
const loginPassword = byId("login-password");
const loginError = byId("login-error");
const loginSubmit = byId("login-submit");
const userCard = byId("user-card");
const userFullName = byId("user-full-name");
const userRoleBadge = byId("user-role-badge");
const userMeta = byId("user-meta");
const userBranchPill = byId("user-branch-pill");
const activeBranchSelect = byId("active-branch-select");
const tempPasswordNote = byId("temp-password-note");
const logoutBtn = byId("logout-btn");
const sidebar = byId("sidebar");
const openSidebarBtn = byId("open-sidebar");
const closeSidebarBtn = byId("close-sidebar");
const toggleInspectorBtn = byId("toggle-inspector");
const themeToggleBtn = byId("theme-toggle");

const form = byId("receipt-form");
const fileInput = byId("receipt");
const extractButton = byId("extract");
const status = byId("status");
const preview = byId("preview");
const openPreview = byId("open-preview");
const results = byId("results");
const emptyResults = byId("empty-results");
const sourceLabel = byId("source");
const pageControl = byId("page-control");
const pageSelect = byId("page");
const fieldList = byId("fields");

const conversationForm = byId("conversation-form");
const conversationPanel = byId("conversation-panel");
const manualPanel = byId("manual-panel");
const emptyState = byId("empty-state");
const threadScroll = byId("thread-scroll");
const threadTitle = byId("thread-title");
const agentStatusPill = byId("agent-status-pill");
const revisionBadge = byId("revision-badge");
const checksInspector = byId("checks-inspector");
const recentSessionsList = byId("recent-sessions");

const conversationFile = byId("conversation-file");
const attachedReceipt = byId("attached-receipt");
const composerAttachments = byId("composer-attachments");
const clearAttachmentBtn = byId("clear-attachment");
const composerDropzone = byId("composer-dropzone");
const messageInput = byId("claim-message");
const sendButton = byId("send-message");
const attachButton = byId("attach-receipt");
const replacementFile = byId("replacement-file");
const newClaimButton = byId("new-claim");
const conversation = byId("conversation");
const draftSummary = byId("draft-summary");
const modeButton = byId("change-mode");

const tabButtons = document.querySelectorAll(".inspector-tabs .tab-btn");
const tabPanels = document.querySelectorAll(".inspector-body .tab-panel");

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

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

let receiptId = null;
let previewUrl = null;
let pages = [];
let draft = null;
let conversationReceiptId = null;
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

// Recent sessions list (Claude/Codex thread sidebar)
function readSessionHistory() {
  if (!currentUser) return [];
  try {
    return JSON.parse(localStorage.getItem(userHistoryKey()) || "[]");
  } catch {
    return [];
  }
}

function draftTitle(currentDraft) {
  const amount = currentDraft.claimed_paise;
  return [currentDraft.category || "Expense claim", amount != null ? formatINR.format(amount / 100) : null]
    .filter(Boolean).join(" · ");
}

function saveSessionHistory(currentDraft) {
  if (!currentDraft?.id || !currentUser) return;
  const entry = {
    id: currentDraft.id,
    title: draftTitle(currentDraft),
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
    const mapped = rows.map((item) => ({
      id: item.id,
      title: draftTitle(item),
      status: `rev ${item.revision}`,
      updatedAt: item.updated_at ? Date.parse(item.updated_at) : Date.now(),
    }));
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
    const empty = element("li", "session-empty", "No recent sessions yet.");
    recentSessionsList.append(empty);
    return;
  }
  for (const item of items) {
    const li = element("li", "session-item" + (draft?.id === item.id ? " is-active" : ""));
    const btn = document.createElement("button");
    btn.type = "button";
    const name = element("span", null, item.title);
    const meta = element("small", null, (item.status || "draft").replaceAll("_", " "));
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
  const li = element("li", "message message-assistant");
  const details = element("details", "agent-trace");
  details.open = true;
  details.dataset.status = "running";

  const summary = document.createElement("summary");
  const spinner = element("span", "trace-spinner");
  spinner.setAttribute("aria-hidden", "true");
  const titleSpan = element("span", "trace-title", title);
  const metaSpan = element("span", "trace-meta", "running…");
  const chevron = element("span", "trace-chevron", "▸");
  summary.append(spinner, titleSpan, metaSpan, chevron);

  const stepsList = element("ul", "trace-steps");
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
  const row = element("li", "trace-step");
  if (toolTag) {
    const tag = element("span", "trace-tool-tag", toolTag);
    row.append(tag);
  }
  const text = element("span", null, label);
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
  const item = element("li", "message message-assistant");
  const card = element("div", "agent-card");
  const header = element("div", "agent-card-header");
  const strong = element("strong", null, title);
  const badge = element("span", `badge ${badgeKind}`, badgeText);
  header.append(strong, badge);
  const body = element("p", null, bodyText);
  card.append(header, body);
  item.append(card);
  conversation.append(item);
  syncEmptyState();
  scrollThreadToBottom();
  return item;
}

function updateInspectorChecks(currentDraft, policyData = null) {
  if (!checksInspector) return;
  checksInspector.replaceChildren();

  if (!currentDraft && !policyData) {
    const empty = element("p", "empty-results", "Amount reconciliation, duplicate lookup, and branch budget checks will appear here as the agent runs.");
    checksInspector.append(empty);
    return;
  }

  const addRow = (title, badgeLabel, kind, text, kv = "") => {
    const row = element("div", "check-row");
    const top = element("div", "check-row-top");
    const heading = element("span", null, title);
    const badge = element("span", `badge ${kind}`, badgeLabel);
    top.append(heading, badge);
    const p = element("p", null, text);
    row.append(top, p);
    if (kv) {
      const meta = element("div", "check-kv", kv);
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

  if (policyData?.inputs) {
    const inp = policyData.inputs;
    addRow(
      "Resolved policy inputs",
      "catalog",
      "",
      "Inputs bound to MCP catalog before policy evaluation.",
      `expense_id=${inp.expense_id ?? "—"} · branch_id=${inp.branch_id ?? "—"} · date=${inp.receipt_date ?? "—"}`,
    );
  }

  const res = policyData?.result;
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
  setAgentStatus,
  selectInspectorTab,
  scrollThreadToBottom,
  autoResizeTextarea,
  replaySessionTraces() {
    for (const trace of traceGroups) {
      if (!trace.el.isConnected) conversation.append(trace.el);
    }
    syncEmptyState();
    scrollThreadToBottom();
  },
};

function showPage(index) {
  const page = pages[index];
  if (!page) return;
  sourceLabel.textContent = sourceLabels[page.source];
  sourceLabel.hidden = false;
  fieldList.replaceChildren();

  const entries = fields.filter(([key]) => page[key]).map(([key, label]) => [label, page[key]]);
  for (const field of page.additional_fields ?? []) entries.push([field.label, field]);
  for (const [label, field] of entries) {
    const row = element("div", "field");
    const title = element("dt", null, label);
    const value = element("dd", null, field?.value ?? field?.total_as_written ?? "Not found");
    value.append(element("small", null, `Page ${page.page_number} · "${field.evidence}"`));
    row.append(title, value);
    fieldList.append(row);
  }
}

function renderReceiptPages(receiptPages = []) {
  pages = receiptPages;
  pageSelect.replaceChildren(...pages.map((page, index) => new Option(`Page ${page.page_number}`, index)));
  pageControl.hidden = pages.length < 2;
  results.hidden = !pages.length;
  emptyResults.hidden = Boolean(pages.length);
  sourceLabel.hidden = !pages.length;
  if (!pages.length) return;

  pageSelect.selectedIndex = Math.max(0, pages.findIndex((page) => page.source !== "unreadable"));
  showPage(pageSelect.selectedIndex);
  selectInspectorTab("tab-extracted");
}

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

async function uploadReceipt(file) {
  const data = new FormData();
  data.append("file", file);
  const response = await post("/receipts", data);
  return response.receipt_id;
}

fileInput.addEventListener("change", () => {
  receiptId = null;
  renderReceiptPages();
  resetPreview();
  setStatus("");
  extractButton.textContent = "Upload and check";
  const file = fileInput.files[0];
  if (file && file.size <= maxBytes) {
    showPreview(file, fileInput).catch(() => {
      preview.textContent = "Preview unavailable. You can still try extraction.";
    });
  }
});

pageSelect.addEventListener("change", () => showPage(Number(pageSelect.value)));

async function submitManualReview(event) {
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
      receiptId = await uploadReceipt(file);
    }
    setStatus("Reading receipt…");
    const review = await post(
      `/receipts/${encodeURIComponent(receiptId)}/review`,
      JSON.stringify(claim),
      { "Content-Type": "application/json" }
    );
    renderReceiptPages(review.pages);
    const check = review.amount_check;
    updateInspectorChecks({ amount_check: check }, null);
    if (check.status === "mismatch") {
      setStatus(
        `You claimed ${formatINR.format(check.claimed_paise / 100)}. The receipt shows ${formatINR.format(check.receipt_paise / 100)}. Check the claimed amount against the original.`,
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
}
form.addEventListener("submit", submitManualReview);

function appendInlineMarkdown(parent, text) {
  const tokenRe = /`([^`\n]+)`|\*\*([^*\n]+(?:\*[^*\n]+)*)\*\*|\*([^*\s](?:[^*\n]*[^*\s])?)\*/g;
  let lastIndex = 0;
  let match;
  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIndex) {
      parent.append(document.createTextNode(text.slice(lastIndex, match.index)));
    }
    if (match[1] !== undefined) {
      const code = element("code", null, match[1]);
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
  const container = element("div", "message-body");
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
      const h = element("p", "msg-heading");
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

function chatLine(role, content) {
  const item = element("li", "message message-" + role);
  const header = element("div", "message-role");
  if (role === "assistant") {
    const avatar = element("span", "role-avatar", "₹");
    avatar.setAttribute("aria-hidden", "true");
    header.append(avatar);
  }
  const speaker = element("span", null, role === "employee" ? "You" : "Expense Agent");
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

async function streamUnifiedTurn(payload) {
  const response = await fetch("/agent/turn/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    if (response.status === 401) showLoginScreen("Your session expired. Please sign in again.");
    const body = await response.json().catch(() => null);
    const error = new Error(typeof body?.detail === "string" ? body.detail : `Request failed (HTTP ${response.status}).`);
    error.status = response.status;
    throw error;
  }
  if (!response.body) throw new Error("The agent stream is unavailable.");

  beginTrace("Agent thinking & tools");
  let pending = "";
  try {
    for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
      pending += chunk;
      const lines = pending.split("\n");
      pending = lines.pop();
      for (const line of lines) {
        if (!line) continue;
        const event = JSON.parse(line);
        if (event.type === "thought") addTraceStep(event.message, "agent.plan");
        if (event.type === "tool_call") addTraceStep(event.message || `Calling ${event.tool}`, event.tool || "tool");
        if (event.type === "tool_result") addTraceStep(event.message || `${event.tool} completed`, event.tool ? `${event.tool}:done` : "tool.result");
        if (event.type === "reflection") addTraceStep(event.message, "guardrail.reflect");
        if (event.type === "result") {
          endTrace("done", event.turn?.needs_receipt ? "Receipt needed" : "Turn complete");
          return event.turn;
        }
        if (event.type === "error") {
          addTraceStep(event.message, "error");
          endTrace("error", "Step failed");
          const error = new Error(event.message);
          error.status = event.status;
          throw error;
        }
      }
    }
    throw new Error("The connection ended before the agent replied. Try again.");
  } catch (err) {
    if (activeTrace) endTrace("error", "Stream interrupted");
    throw err;
  }
}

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

function setReceiptButton(label) {
  attachButton.title = label;
  attachButton.setAttribute("aria-label", label);
  attachButton.querySelector(".attach-label").textContent = label;
}

function setConversationBusy(busy) {
  for (const control of [sendButton, conversationFile, messageInput, modeButton, newClaimButton, attachButton]) {
    control.disabled = busy;
  }
}

function syncDraftChrome(updatedDraft) {
  if (traceOwnerDraftId && traceOwnerDraftId !== updatedDraft.id) {
    traceGroups.length = 0;
  }
  traceOwnerDraftId = updatedDraft.id;
  draft = updatedDraft;

  conversationReceiptId = draft.receipt_id;
  if (currentUser) sessionStorage.setItem(userDraftKey(), draft.id);
  setReceiptButton("Replace receipt");
  setAttachmentChip("Receipt attached");
  messageInput.value = "";
  autoResizeTextarea();
  messageInput.placeholder = "Reply to the agent or ask a question…";

  threadTitle.textContent = draftTitle(draft);
  draftSummary.textContent = `Draft ${draft.id.slice(0, 8)} · rev ${draft.revision}`;
  draftSummary.hidden = false;
  revisionBadge.textContent = `rev ${draft.revision}`;
  revisionBadge.hidden = false;

  saveSessionHistory(draft);

  renderReceiptPages(draft.pages);
  if (!previewUrl) {
    const savedReceipt = "/claims/drafts/" + encodeURIComponent(draft.id) + "/receipt?revision=" + draft.revision;
    openPreview.href = savedReceipt;
    openPreview.hidden = false;
    preview.textContent = "Open the saved receipt link above to inspect the original file.";
  }
}

function showDraft(updatedDraft) {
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
  const placeholder = element("p", null, "Your receipt preview will appear here.");
  preview.replaceChildren(placeholder);
}

function startAnotherDraft() {
  draft = null;
  preClaimHistory = [];
  activeTrace = null;
  traceOwnerDraftId = null;
  traceGroups.length = 0;
  document.dispatchEvent(new CustomEvent("expense:draft", { detail: null }));
  conversationReceiptId = null;
  if (currentUser) sessionStorage.removeItem(userDraftKey());
  conversationForm.reset();
  autoResizeTextarea();
  setReceiptButton("Attach receipt");
  setAttachmentChip("");
  messageInput.placeholder = "Describe your expense (e.g., Raise a travel expense for ₹1,850) or drop a receipt…";
  threadTitle.textContent = "New Expense Claim";
  draftSummary.hidden = true;
  revisionBadge.hidden = true;
  setAgentStatus("Ready", "idle");
  renderSessionHistory();
  conversation.replaceChildren();
  syncEmptyState();
  updateInspectorChecks(null, null);
  renderReceiptPages();
  resetPreview();
  setStatus("");
}

modeButton.addEventListener("click", () => {
  const manual = manualPanel.hidden;
  manualPanel.hidden = !manual;
  conversationPanel.hidden = manual;
  modeButton.textContent = manual ? "Switch to Agent Workspace" : "Enter details manually";
  threadTitle.textContent = manual ? "Manual Receipt Verification" : (draft ? threadTitle.textContent : "New Expense Claim");
  renderReceiptPages();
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

async function restoreDraft(id) {
  setAgentStatus("Loading…", "working");
  const response = await fetch(`/claims/drafts/${encodeURIComponent(id)}`);
  if (response.status === 401) {
    showLoginScreen("Please sign in to view your saved draft.");
    return;
  }
  if (response.ok) {
    if (draft?.id !== id) resetPreview();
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

async function sendReply(event) {
  event.preventDefault();
  if (sendButton.disabled) return;
  const message = messageInput.value.trim();
  if (!message) {
    setStatus("Enter a message about your claim.", "error");
    return;
  }
  setConversationBusy(true);
  setAgentStatus("Thinking…", "working");
  try {
    if (await handlePolicyReply(message)) return;
    chatLine("employee", message);
    messageInput.value = "";
    autoResizeTextarea();
    setStatus("");

    if (!draft && !conversationReceiptId && conversationFile.files[0]) {
      const selected = conversationFile.files[0];
      if (selected.size === 0 || selected.size > maxBytes) {
        setStatus("Attach a receipt file (PDF, PNG, or JPEG up to 10 MiB) before starting.", "error");
        setAgentStatus("Needs receipt", "attention");
        return;
      }
      beginTrace("Uploading receipt");
      addTraceStep(`Uploading ${selected.name}`, "upload.receipt");
      conversationReceiptId = await uploadReceipt(selected);
      endTrace("done", "Receipt uploaded");
    }

    const turn = await streamUnifiedTurn({
      message,
      draft_id: draft?.id || null,
      receipt_id: draft ? null : conversationReceiptId,
      revision: draft?.revision ?? null,
      history: draft ? [] : preClaimHistory,
    });

    if (turn.draft) {
      preClaimHistory = [];
      syncDraftChrome(turn.draft);
      updateInspectorChecks(turn.draft, { inputs: turn.inputs || {}, result: turn.policy_review || null });
      document.dispatchEvent(new CustomEvent("expense:turn", { detail: turn }));
    } else {
      chatLine("assistant", turn.reply);
      preClaimHistory.push({ role: "employee", content: message }, { role: "assistant", content: turn.reply });
      preClaimHistory = preClaimHistory.slice(-10);
      setAgentStatus(turn.needs_receipt ? "Needs receipt" : "Ready", turn.needs_receipt ? "attention" : "idle");
    }
    setStatus("");
  } catch (error) {
    if (error.status === 409 && draft) {
      try {
        await restoreDraft(draft.id);
        messageInput.value = message;
        autoResizeTextarea();
        setStatus("The draft changed. Review the latest reply before submitting again.", "review");
      } catch (refreshError) {
        setStatus(refreshError.message, "error");
      }
    } else {
      setStatus(error instanceof TypeError ? "Could not reach the server. Try again." : error.message, "error");
      setAgentStatus("Error", "error");
    }
  } finally {
    setConversationBusy(false);
  }
}
conversationForm.addEventListener("submit", sendReply);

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

async function handleReplacementUpload(selected) {
  if (!selected || !draft) return;
  const current = draft;
  const data = new FormData();
  data.append("file", selected);
  data.append("revision", current.revision);
  setConversationBusy(true);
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
    setConversationBusy(false);
  }
}

attachButton.addEventListener("click", () => (draft ? replacementFile : conversationFile).click());
replacementFile.addEventListener("change", async () => {
  const selected = replacementFile.files[0];
  replacementFile.value = "";
  await handleReplacementUpload(selected);
});
