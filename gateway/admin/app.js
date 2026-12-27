/*
 * Apron Admin — gateway dashboard with guarded actions (Phase A reads + Phase B).
 *
 * Vanilla JS, no dependencies, same-origin only. The Bearer token lives in
 * sessionStorage and is sent only as an Authorization header to /v1.
 * All API strings are rendered via textContent / DOM nodes only — never
 * HTML string injection.
 */
"use strict";

const TOKEN_KEY = "apron.admin.token";

const state = {
  token: "",
  flashBanner: null,
};

let viewGeneration = 0;
const activeBlobUrls = new Set();

const banner = document.getElementById("banner");
const loginPanel = document.getElementById("login-panel");
const loginForm = document.getElementById("login-form");
const loginInput = document.getElementById("token-input");
const loginSubmit = document.getElementById("login-submit");
const nav = document.getElementById("nav");
const signOutButton = document.getElementById("sign-out");
const view = document.getElementById("view");
const modal = document.getElementById("modal");

/* ------------------------------------------------------------------ */
/* DOM helpers                                                         */
/* ------------------------------------------------------------------ */

function h(tag, opts, ...children) {
  const node = document.createElement(tag);
  const options = opts || {};
  for (const key of Object.keys(options)) {
    const value = options[key];
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = String(value);
    else if (key === "text") node.textContent = String(value);
    else if (key === "on") {
      for (const evt of Object.keys(value)) node.addEventListener(evt, value[evt]);
    } else if (value === true) node.setAttribute(key, "");
    else node.setAttribute(key, String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function dash(value) {
  if (value === null || value === undefined || value === "") return "—";
  return String(value);
}

function mono(value) {
  if (value === null || value === undefined || value === "") {
    return h("span", { class: "muted" }, "—");
  }
  return h("code", { class: "mono code-wrap" }, String(value));
}

function kvList(rows) {
  const dl = h("dl", { class: "kv" });
  for (const [label, value] of rows) {
    const row = h("div", { class: "kv-row" });
    row.append(h("dt", { text: label }));
    const dd = h("dd");
    if (value instanceof Node) dd.append(value);
    else dd.textContent = dash(value);
    row.append(dd);
    dl.append(row);
  }
  return dl;
}

function buildTable(headers, rows) {
  const table = h("table", { class: "data-table" });
  const thead = h("thead");
  const headRow = h("tr");
  for (const label of headers) headRow.append(h("th", { scope: "col", text: label }));
  thead.append(headRow);
  const tbody = h("tbody");
  for (const cells of rows) {
    const tr = h("tr");
    for (const cell of cells) {
      const td = h("td");
      if (cell instanceof Node) td.append(cell);
      else td.textContent = dash(cell);
      tr.append(td);
    }
    tbody.append(tr);
  }
  table.append(thead, tbody);
  return h("div", { class: "table-wrap" }, table);
}

function emptyState(text) {
  return h("p", { class: "empty", text: text });
}

function viewHeader(title, subtitle, actions) {
  const left = h("div", { class: "view-title" });
  left.append(h("h1", { text: title }));
  if (subtitle) left.append(h("p", { class: "muted", text: subtitle }));
  const head = h("div", { class: "view-head" }, left);
  if (actions) {
    const box = h("div", { class: "view-actions" });
    if (Array.isArray(actions)) box.append(...actions);
    else box.append(actions);
    head.append(box);
  }
  return head;
}

function errorPanel(err) {
  const box = h("div", { class: "panel-error" });
  box.append(h("p", { class: "error-text", text: describeError(err) }));
  const retry = h("button", { class: "btn btn-small", type: "button", text: "Retry" });
  retry.addEventListener("click", () => renderRoute());
  box.append(retry);
  return box;
}

function refreshButton() {
  const btn = h("button", { class: "btn btn-small", type: "button", text: "Refresh" });
  btn.addEventListener("click", () => renderRoute());
  return btn;
}

/* ------------------------------------------------------------------ */
/* Formatting / URL safety                                             */
/* ------------------------------------------------------------------ */

function toNumber(value) {
  if (value === null || value === undefined || value === "") return NaN;
  return Number(value);
}

function formatBytes(value) {
  if (value === null || value === undefined || value === "") return "—";
  const n = toNumber(value);
  if (!Number.isFinite(n) || n < 0) return "—";
  if (n < 1024) return `${n} B`;
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let size = n;
  let i = -1;
  do {
    size /= 1024;
    i += 1;
  } while (size >= 1024 && i < units.length - 1);
  return `${size.toFixed(1)} ${units[i]}`;
}

function formatDurationMs(ms) {
  if (ms === null || ms === undefined || ms === "") return "—";
  const n = toNumber(ms);
  if (!Number.isFinite(n) || n < 0) return "—";
  if (n < 1000) return `${Math.round(n)} ms`;
  const totalSec = n / 1000;
  if (totalSec < 60) return `${totalSec.toFixed(1)} s`;
  const mins = Math.floor(totalSec / 60);
  const secs = Math.round(totalSec - mins * 60);
  return `${mins}m ${secs}s`;
}

function formatDateTime(value) {
  if (value === null || value === undefined || value === "") return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  return d.toLocaleString();
}

function formatRemaining(value) {
  if (value === null || value === undefined || value === "") return "";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return "";
  const ms = d.getTime() - Date.now();
  if (ms <= 0) return "expired";
  const s = Math.round(ms / 1000);
  if (s < 60) return `in ${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `in ${m}m ${s % 60}s`;
  const hours = Math.floor(m / 60);
  if (hours < 24) return `in ${hours}h ${m % 60}m`;
  return `in ${Math.floor(hours / 24)}d ${hours % 24}h`;
}

function expiryText(value) {
  const formatted = formatDateTime(value);
  if (formatted === "—") return "—";
  const remaining = formatRemaining(value);
  return remaining ? `${formatted} (${remaining})` : formatted;
}

function safeHttpUrl(raw) {
  if (typeof raw !== "string" || !raw.trim()) return null;
  let url;
  try {
    url = new URL(raw.trim());
  } catch (_) {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  return url;
}

function maskUrl(raw) {
  const text = typeof raw === "string" ? raw.trim() : "";
  if (!text) return "—";
  let url;
  try {
    url = new URL(text);
  } catch (_) {
    return "•••••••• (unparseable URL)";
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    return "•••••••• (non-http URL)";
  }
  const query = url.search ? "?…" : "";
  const hash = url.hash ? "#…" : "";
  return `${url.origin}${url.pathname}${query}${hash}`;
}

function isSeatStatePath(path) {
  if (typeof path !== "string") return false;
  const first = path.replace(/^\/+/, "").split("/")[0];
  return first === ".seat-state";
}

function basename(path) {
  if (typeof path !== "string") return "";
  const parts = path.split("/").filter(Boolean);
  const last = parts.length ? parts[parts.length - 1] : "";
  return last.replace(/[\\/\u0000-\u001f]/g, "_");
}

function encodeArtifactPath(path) {
  return String(path)
    .split("/")
    .filter((seg) => seg !== "")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
}

/* ------------------------------------------------------------------ */
/* API client                                                          */
/* ------------------------------------------------------------------ */

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

function extractDetail(data) {
  if (data === null || data === undefined) return "";
  if (typeof data === "string") return data;
  if (typeof data !== "object") return String(data);
  const detail = data.detail !== undefined ? data.detail : data;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object") {
    const parts = [];
    for (const key of ["error", "message", "code"]) {
      if (typeof detail[key] === "string" && detail[key]) parts.push(detail[key]);
    }
    if (parts.length) return parts.join(" — ");
    try {
      return JSON.stringify(detail);
    } catch (_) {
      return "";
    }
  }
  return "";
}

async function readError(res) {
  let detail = "";
  try {
    const data = await res.clone().json();
    detail = extractDetail(data);
  } catch (_) {
    /* non-JSON error body */
  }
  const statusLine = `HTTP ${res.status}${res.statusText ? ` ${res.statusText}` : ""}`;
  return new ApiError(res.status, detail ? `${statusLine} — ${detail}` : statusLine);
}

async function fetchWithAuth(path, { method = "GET", body, signal } = {}) {
  const headers = new Headers();
  if (state.token) headers.set("Authorization", `Bearer ${state.token}`);
  const init = {
    method,
    headers,
    credentials: "omit",
    cache: "no-store",
    signal,
  };
  if (body !== undefined) {
    headers.set("Content-Type", "application/json");
    init.body = JSON.stringify(body);
  }
  try {
    return await fetch(path, init);
  } catch (err) {
    const reason = err && err.message ? err.message : "request failed";
    throw new ApiError(0, `Network error — could not reach the gateway (${reason}).`);
  }
}

async function getJson(path, { allowStatus = [], signal } = {}) {
  const res = await fetchWithAuth(path, { signal });
  if (!res.ok && !allowStatus.includes(res.status)) throw await readError(res);
  let data = null;
  const contentType = (res.headers.get("content-type") || "").toLowerCase();
  if (contentType.includes("json")) {
    try {
      data = await res.json();
    } catch (_) {
      if (res.ok) throw new ApiError(res.status, "Invalid JSON response from gateway.");
    }
  }
  return { res, data };
}

async function sendJson(path, { method = "POST", body, signal } = {}) {
  const res = await fetchWithAuth(path, { method, body, signal });
  if (!res.ok) throw await readError(res);
  let data = null;
  const contentType = (res.headers.get("content-type") || "").toLowerCase();
  if (contentType.includes("json")) {
    try {
      data = await res.json();
    } catch (_) {
      throw new ApiError(res.status, "Invalid JSON response from gateway.");
    }
  }
  return { res, data };
}

async function getBlob(path, { signal } = {}) {
  const res = await fetchWithAuth(path, { signal });
  if (!res.ok) throw await readError(res);
  try {
    return await res.blob();
  } catch (err) {
    const reason = err && err.message ? err.message : "unknown error";
    throw new ApiError(res.status, `Could not read response body as a Blob (${reason}).`);
  }
}

function describeError(err) {
  if (err instanceof ApiError) {
    if (err.status === 401) {
      return "401 Unauthorized — token missing, invalid, or expired. Sign out and enter a valid token.";
    }
    if (err.status === 403) {
      return err.message.includes("HTTP 403") ? err.message : `403 Forbidden — ${err.message}`;
    }
    return err.message;
  }
  return err && err.message ? err.message : String(err || "Unknown error");
}

/* ------------------------------------------------------------------ */
/* Banner + storage + clipboard + blob helpers                         */
/* ------------------------------------------------------------------ */

function showBanner(message, kind = "error") {
  banner.textContent = String(message);
  banner.className = `banner banner-${kind}`;
  banner.hidden = false;
}

function clearBanner() {
  banner.textContent = "";
  banner.className = "banner";
  banner.hidden = true;
}

function readStoredToken() {
  try {
    return window.sessionStorage.getItem(TOKEN_KEY) || "";
  } catch (_) {
    return "";
  }
}

function storeToken(token) {
  try {
    window.sessionStorage.setItem(TOKEN_KEY, token);
  } catch (_) {
    /* storage unavailable — token stays in memory for this page only */
  }
}

function clearStoredToken() {
  try {
    window.sessionStorage.removeItem(TOKEN_KEY);
  } catch (_) {
    /* ignore */
  }
}

async function copyText(text) {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    await navigator.clipboard.writeText(text);
    return;
  }
  const helper = h("textarea", {
    class: "clipboard-helper",
    readonly: true,
    "aria-hidden": "true",
  });
  helper.value = text;
  document.body.append(helper);
  try {
    helper.select();
    const ok = document.execCommand("copy");
    if (!ok) throw new Error("copy command rejected");
  } finally {
    helper.remove();
  }
}

async function copyWithFeedback(button, text) {
  const original = button.textContent;
  try {
    await copyText(text);
    button.textContent = "Copied";
  } catch (_) {
    button.textContent = "Copy failed";
    showBanner(
      "Could not copy to clipboard (browser blocked clipboard access). Reveal the value and copy it manually."
    );
  }
  window.setTimeout(() => {
    button.textContent = original;
  }, 1400);
}

function trackUrl(url) {
  activeBlobUrls.add(url);
  return url;
}

function revokeUrl(url) {
  if (!url) return;
  activeBlobUrls.delete(url);
  try {
    URL.revokeObjectURL(url);
  } catch (_) {
    /* ignore */
  }
}

function cleanupView() {
  for (const url of activeBlobUrls) {
    try {
      URL.revokeObjectURL(url);
    } catch (_) {
      /* ignore */
    }
  }
  activeBlobUrls.clear();
}

function triggerDownload(blob, filename) {
  const url = trackUrl(URL.createObjectURL(blob));
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename || "download";
  anchor.rel = "noopener";
  anchor.className = "visually-hidden";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => revokeUrl(url), 1200);
}

/* ------------------------------------------------------------------ */
/* Modal dialog                                                        */
/* ------------------------------------------------------------------ */

let modalState = null;

function resetModal() {
  const current = modalState;
  modalState = null;
  if (modal) {
    clear(modal);
    if (modal.open && typeof modal.close === "function") modal.close();
  }
  if (current && typeof current.onClose === "function") {
    try {
      current.onClose();
    } catch (_) {
      /* ignore cleanup errors */
    }
  }
  if (current && current.opener && typeof current.opener.focus === "function") {
    try {
      current.opener.focus();
    } catch (_) {
      /* opener may be gone after navigation */
    }
  }
}

if (modal) {
  modal.addEventListener("cancel", (event) => {
    if (modalState && modalState.pending) event.preventDefault();
  });
  modal.addEventListener("close", () => {
    if (modalState) resetModal();
  });
  modal.addEventListener("click", (event) => {
    if (event.target === modal && !(modalState && modalState.pending)) resetModal();
  });
}

function openDialog(config) {
  if (!modal) return null;
  const existingOpener = modalState ? modalState.opener : null;
  const opener = config.opener || existingOpener || document.activeElement;
  const dialogState = {
    opener,
    pending: false,
    onClose: config.onClose || null,
  };
  modalState = dialogState;
  clear(modal);

  const heading = h("h2", {
    id: "modal-title",
    class: "modal-title",
    text: config.title || "Confirm",
  });
  const body = h("div", { class: "modal-body" });
  const content = config.content;
  if (content instanceof Node) body.append(content);
  else if (Array.isArray(content)) body.append(...content.flat(Infinity).filter((c) => c !== null && c !== undefined));
  else if (content !== null && content !== undefined && content !== false) body.append(String(content));

  const errorText = h("p", { class: "error-text" });
  const errorBox = h(
    "div",
    { class: "panel-error modal-error", role: "alert", hidden: true },
    errorText
  );
  const footer = h("div", { class: "modal-actions" });

  const cancelBtn = config.hideCancel
    ? null
    : h("button", {
        class: "btn",
        type: "button",
        text: config.cancelLabel || "Cancel",
      });
  const confirmBtn = config.hideConfirm
    ? null
    : h("button", {
        class: config.confirmClass || "btn btn-primary",
        type: "button",
        text: config.confirmLabel || "Confirm",
      });

  if (cancelBtn) footer.append(cancelBtn);
  if (confirmBtn) footer.append(confirmBtn);

  const frame = h("div", { class: "modal-frame" }, heading, body, errorBox, footer);
  modal.append(frame);
  modal.setAttribute("aria-labelledby", "modal-title");
  modal.setAttribute("aria-modal", "true");

  const ctrl = {
    body,
    errorBox,
    confirmBtn,
    cancelBtn,
    get pending() {
      return dialogState.pending;
    },
    showError(err) {
      errorText.textContent =
        err instanceof Error ? describeError(err) : String(err || "Unknown error");
      errorBox.hidden = false;
    },
    clearError() {
      errorText.textContent = "";
      errorBox.hidden = true;
    },
    updateConfirm() {
      if (!confirmBtn) return;
      const blocked = typeof config.isConfirmDisabled === "function" && config.isConfirmDisabled(ctrl);
      confirmBtn.disabled = dialogState.pending || Boolean(blocked);
    },
    close() {
      if (modalState === dialogState) resetModal();
    },
  };

  ctrl.updateConfirm();

  if (cancelBtn) {
    cancelBtn.addEventListener("click", () => {
      if (!dialogState.pending) resetModal();
    });
  }

  if (confirmBtn) {
    confirmBtn.addEventListener("click", async () => {
      if (dialogState.pending || confirmBtn.disabled) return;
      ctrl.clearError();
      if (typeof config.onConfirm !== "function") {
        ctrl.close();
        return;
      }
      const originalLabel = confirmBtn.textContent;
      dialogState.pending = true;
      ctrl.updateConfirm();
      if (cancelBtn) cancelBtn.disabled = true;
      confirmBtn.textContent = config.pendingLabel || "Working…";
      try {
        const result = await config.onConfirm(ctrl);
        if (result && result.keepOpen) {
          /* handler keeps the same dialog open */
        } else if (modalState === dialogState) {
          resetModal();
          return;
        }
      } catch (err) {
        if (modalState === dialogState) ctrl.showError(err);
      } finally {
        dialogState.pending = false;
        if (modalState === dialogState) {
          confirmBtn.textContent = originalLabel;
          if (cancelBtn) cancelBtn.disabled = false;
          ctrl.updateConfirm();
        }
      }
    });
  }

  if (!modal.open && typeof modal.showModal === "function") {
    modal.showModal();
  } else if (!modal.open) {
    modal.setAttribute("open", "");
  }

  if (typeof config.onMount === "function") config.onMount(ctrl);

  const focusTarget = config.initialFocus || cancelBtn || confirmBtn || modal;
  if (focusTarget && typeof focusTarget.focus === "function") {
    try {
      focusTarget.focus();
    } catch (_) {
      /* ignore focus failures */
    }
  }
  return ctrl;
}

function flashAndNavigate(hash, message) {
  state.flashBanner = message ? { message, kind: "info" } : null;
  if (window.location.hash === hash) renderRoute();
  else window.location.hash = hash;
}

/* ------------------------------------------------------------------ */
/* Auth / login / sign-out                                             */
/* ------------------------------------------------------------------ */

function enterApp() {
  clearBanner();
  loginPanel.hidden = true;
  view.hidden = false;
  nav.hidden = false;
  signOutButton.hidden = false;
  renderRoute();
}

function signOut() {
  resetModal();
  clearStoredToken();
  state.token = "";
  state.flashBanner = null;
  viewGeneration += 1;
  cleanupView();
  clearBanner();
  clear(view);
  view.hidden = true;
  nav.hidden = true;
  signOutButton.hidden = true;
  loginPanel.hidden = false;
  loginInput.value = "";
  loginInput.focus();
}

async function verifyTokenAndEnter() {
  if (loginSubmit.disabled) return;
  const token = (loginInput.value || "").trim();
  if (!token) {
    showBanner("Enter a Bearer token to sign in.");
    loginInput.focus();
    return;
  }
  loginSubmit.disabled = true;
  const previousToken = state.token;
  state.token = token;
  try {
    await getJson("/v1/seats?device_status=0");
  } catch (err) {
    state.token = previousToken;
    loginSubmit.disabled = false;
    showBanner(describeError(err));
    return;
  }
  loginSubmit.disabled = false;
  storeToken(token);
  loginInput.value = "";
  enterApp();
}

/* ------------------------------------------------------------------ */
/* Router                                                              */
/* ------------------------------------------------------------------ */

function parseRoute() {
  const raw = (window.location.hash || "").replace(/^#\/?/, "");
  const path = raw.split("?")[0];
  const parts = path.split("/").filter((p) => p !== "");
  const decoded = parts.map((p) => {
    try {
      return decodeURIComponent(p);
    } catch (_) {
      return p;
    }
  });
  const section = (decoded[0] || "overview").toLowerCase();
  const id = decoded.length > 1 ? decoded[1] : null;
  return { section, id };
}

function updateNav(section) {
  const active = section === "workspaces" || section === "recordings" || section === "seats"
    ? section
    : section === "overview"
      ? "overview"
      : "";
  for (const link of nav.querySelectorAll("[data-nav]")) {
    const isActive = link.getAttribute("data-nav") === active;
    link.classList.toggle("active", isActive);
    if (isActive) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

function renderRoute() {
  if (!state.token) return;
  resetModal();
  viewGeneration += 1;
  const gen = viewGeneration;
  cleanupView();
  clearBanner();
  const flash = state.flashBanner;
  state.flashBanner = null;
  if (flash) showBanner(flash.message, flash.kind || "info");
  clear(view);
  const route = parseRoute();
  updateNav(route.section);
  switch (route.section) {
    case "overview":
      renderOverview(view, gen);
      break;
    case "seats":
      renderSeats(view, gen);
      break;
    case "workspaces":
      if (route.id) renderWorkspaceDetail(view, gen, route.id);
      else renderWorkspaces(view, gen);
      break;
    case "recordings":
      if (route.id) renderRecordingDetail(view, gen, route.id);
      else renderRecordings(view, gen);
      break;
    default:
      renderNotFound(view, gen, route.section);
  }
}

function renderNotFound(container, gen, section) {
  container.append(
    viewHeader("Not found", "Unknown admin UI section.", refreshButton())
  );
  const card = h("section", { class: "card" });
  card.append(
    h("p", { class: "muted" }, "No view matches ", h("code", { class: "mono" }, String(section || "")), ".")
  );
  const home = h("a", { href: "#/overview", class: "btn btn-small", text: "Go to overview" });
  card.append(home);
  container.append(card);
  if (gen !== viewGeneration) return;
}

/* ------------------------------------------------------------------ */
/* Overview                                                            */
/* ------------------------------------------------------------------ */

async function renderOverview(container, gen) {
  container.append(
    viewHeader(
      "Overview",
      "Global gateway health plus seats visible to your token.",
      refreshButton()
    )
  );
  const content = h("div", { class: "stack" });
  content.append(h("p", { class: "muted", text: "Loading overview…" }));
  container.append(content);

  const [healthR, readyR, seatsR] = await Promise.allSettled([
    getJson("/health"),
    getJson("/ready", { allowStatus: [503] }),
    getJson("/v1/seats?device_status=0"),
  ]);
  if (gen !== viewGeneration) return;
  clear(content);

  const failures = [healthR, readyR, seatsR]
    .filter((r) => r.status === "rejected")
    .map((r) => r.reason);
  const authFailure = failures.find(
    (e) => e instanceof ApiError && (e.status === 401 || e.status === 403)
  );
  if (failures.length) showBanner(describeError(authFailure || failures[0]));

  const healthCard = h("section", { class: "card" });
  healthCard.append(h("h2", { text: "Gateway health" }));
  healthCard.append(
    h("p", {
      class: "muted small",
      text: "GET /health — global gateway totals (not scoped to your token).",
    })
  );
  if (healthR.status === "fulfilled") {
    const d = isObject(healthR.value.data) ? healthR.value.data : {};
    healthCard.append(
      kvList([
        ["Status", d.ok === true ? "ok" : "not ok"],
        ["Service", d.service],
        ["Workers", d.workers],
        ["Free", d.free],
        ["Leased", d.leased],
        ["Parked", d.parked],
      ])
    );
  } else {
    healthCard.append(errorPanel(healthR.reason));
  }

  const readyCard = h("section", { class: "card" });
  readyCard.append(h("h2", { text: "Gateway readiness" }));
  readyCard.append(
    h("p", {
      class: "muted small",
      text: "GET /ready — global readiness (503 = no free healthy seat), not scoped to your token.",
    })
  );
  if (readyR.status === "fulfilled") {
    const { res, data } = readyR.value;
    const d = isObject(data) ? data : {};
    readyCard.append(
      kvList([
        ["HTTP status", String(res.status)],
        ["Accepting leases", d.ok === true ? "yes" : "no"],
        ["Healthy worker", d.healthy_workers === true ? "yes" : "no"],
        ["Free", d.free],
        ["Free desktop", d.free_desktop],
        ["Free phone", d.free_phone],
        ["Leased", d.leased],
        ["Parked", d.parked],
      ])
    );
  } else {
    readyCard.append(errorPanel(readyR.reason));
  }

  const seatsCard = h("section", { class: "card" });
  seatsCard.append(h("h2", { text: "Visible seats" }));
  seatsCard.append(
    h("p", {
      class: "muted small",
      text: "Counts computed from the token-filtered GET /v1/seats?device_status=0 seats array — not the top-level global totals.",
    })
  );

  let seats = [];
  if (seatsR.status === "fulfilled") {
    const data = isObject(seatsR.value.data) ? seatsR.value.data : {};
    seats = Array.isArray(data.seats) ? data.seats.filter(isObject) : [];
    seatsCard.append(
      kvList([
        ["Visible seats", seats.length],
        ["Desktop", seats.filter((s) => s.kind === "desktop").length],
        ["Phone", seats.filter((s) => s.kind === "phone").length],
        ["Free", seats.filter((s) => s.state === "free").length],
        ["Leased", seats.filter((s) => s.state === "leased").length],
        ["Parked", seats.filter((s) => s.state === "parked").length],
      ])
    );
  } else {
    seatsCard.append(errorPanel(seatsR.reason));
  }

  const leasesCard = h("section", { class: "card" });
  leasesCard.append(h("h2", { text: "Active leases" }));
  leasesCard.append(
    h("p", {
      class: "muted small",
      text: "Leased seats visible to your token, with lease expiry (local time and remaining at load).",
    })
  );
  if (seatsR.status !== "fulfilled") {
    leasesCard.append(errorPanel(seatsR.reason));
  } else {
    const leased = seats.filter((s) => s.state === "leased");
    if (!leased.length) {
      leasesCard.append(emptyState("No active leases visible to this token."));
    } else {
      const rows = leased.map((seat) => [
        mono(seat.id),
        dash(seat.kind),
        mono(seat.session_id),
        dash(seat.agent_id),
        mono(seat.job_id),
        expiryText(seat.expires_at),
      ]);
      leasesCard.append(
        buildTable(["Seat", "Kind", "Session", "Agent", "Job", "Expires"], rows)
      );
    }
  }

  const docsCard = h("section", { class: "card" });
  docsCard.append(h("h2", { text: "API docs" }));
  const docsLine = h("p", { class: "muted" }, "OpenAPI reference: ");
  docsLine.append(
    h("a", { href: "/docs", target: "_blank", rel: "noopener noreferrer", text: "/docs" }),
    " · ",
    h("a", { href: "/openapi.json", target: "_blank", rel: "noopener noreferrer", text: "/openapi.json" })
  );
  docsCard.append(docsLine);

  const pair = h("div", { class: "grid-2" }, healthCard, readyCard);
  content.append(pair, seatsCard, leasesCard, docsCard);
}

/* ------------------------------------------------------------------ */
/* Seats                                                               */
/* ------------------------------------------------------------------ */

function stateBadge(stateValue) {
  const value = typeof stateValue === "string" ? stateValue : "";
  const cls = ["free", "leased", "parked"].includes(value) ? `state-${value}` : "state-other";
  return h("span", { class: `badge ${cls}` }, value || "—");
}

function seatDetailRows(seat) {
  const rows = [["Ephemeral", seat.ephemeral === true ? "yes" : "no"]];
  if (seat.warm_spawned === true) rows.push(["Warm spawned", "yes"]);
  if (seat.parked_at) rows.push(["Parked at", formatDateTime(seat.parked_at)]);
  if (seat.kind === "desktop") {
    rows.push(["vnc token expires", formatDateTime(seat.vnc_token_expires_at)]);
    rows.push(["control code expires", expiryText(seat.vnc_control_code_expires_at)]);
    rows.push(["control until", expiryText(seat.vnc_control_until)]);
    rows.push(["seat work max", formatBytes(seat.seat_work_max_bytes)]);
    rows.push(["seat work capacity", formatBytes(seat.seat_work_capacity_bytes)]);
  } else if (seat.kind === "phone") {
    rows.push(["bound serial", seat.bound_serial]);
    if (seat.provider) rows.push(["provider", String(seat.provider)]);
    if (seat.provider_session_id) {
      rows.push(["provider session", String(seat.provider_session_id)]);
    }
    if (typeof seat.device_ready === "boolean") {
      rows.push(["device ready", seat.device_ready ? "yes" : "no"]);
      rows.push(["device state", seat.device_state]);
      rows.push(["device serial", seat.device_serial]);
      if (seat.device_error) rows.push(["device error", String(seat.device_error)]);
    } else {
      rows.push(["device", "not probed (use “Probe phone devices”)"]);
    }
  }
  return rows;
}

function watchCell(vncUrl) {
  const raw = typeof vncUrl === "string" ? vncUrl.trim() : "";
  if (!raw) return h("span", { class: "muted" }, "—");
  const display = h("code", { class: "mono url-mask", text: maskUrl(raw) });
  const revealBtn = h("button", {
    class: "btn btn-small",
    type: "button",
    text: "Reveal",
    "aria-pressed": "false",
  });
  let revealed = false;
  revealBtn.addEventListener("click", () => {
    revealed = !revealed;
    display.textContent = revealed ? raw : maskUrl(raw);
    display.className = revealed ? "mono url-mask revealed" : "mono url-mask";
    revealBtn.textContent = revealed ? "Hide" : "Reveal";
    revealBtn.setAttribute("aria-pressed", revealed ? "true" : "false");
  });
  const copyBtn = h("button", { class: "btn btn-small", type: "button", text: "Copy" });
  copyBtn.addEventListener("click", () => copyWithFeedback(copyBtn, raw));
  const actions = h("div", { class: "button-row" }, revealBtn, copyBtn);
  const parsed = safeHttpUrl(raw);
  if (parsed) {
    actions.append(
      h("a", {
        class: "btn btn-small",
        href: parsed.href,
        target: "_blank",
        rel: "noopener noreferrer",
        text: "Open",
      })
    );
  } else {
    actions.append(h("span", { class: "muted small", text: "Open unavailable" }));
  }
  return h("div", { class: "watch-cell" }, display, actions);
}

function seatActionsCell(seat, handlers) {
  const sessionId = typeof seat.session_id === "string" ? seat.session_id : "";
  if (!sessionId) return h("span", { class: "muted" }, "—");
  const wrap = h("div", { class: "seat-actions" });

  const recycleBtn = h("button", {
    class: "btn btn-small btn-danger",
    type: "button",
    text: "Recycle session",
  });
  recycleBtn.addEventListener("click", () => handlers.onRecycle(seat));
  wrap.append(recycleBtn);

  if (seat.kind === "desktop" && seat.state === "leased") {
    const armBtn = h("button", {
      class: "btn btn-small",
      type: "button",
      text: "Arm watch-control",
    });
    armBtn.addEventListener("click", () => handlers.onArmWatchControl(seat));
    wrap.append(armBtn);

    const disableBtn = h("button", {
      class: "btn btn-small",
      type: "button",
      text: "Disable watch-control",
    });
    const controlArmed = Boolean(seat.vnc_control_code_expires_at || seat.vnc_control_until);
    if (!controlArmed) {
      disableBtn.disabled = true;
      disableBtn.title = "No armed or active watch control on this seat.";
    }
    disableBtn.addEventListener("click", () => handlers.onDisableWatchControl(seat));
    wrap.append(disableBtn);
  }
  return wrap;
}

function seatRow(seat, handlers) {
  return [
    mono(seat.id),
    dash(seat.kind),
    stateBadge(seat.state),
    mono(seat.session_id),
    dash(seat.agent_id),
    mono(seat.job_id),
    expiryText(seat.expires_at),
    seatActionsCell(seat, handlers),
    kvList(seatDetailRows(seat)),
    watchCell(seat.vnc_url),
  ];
}

async function renderSeats(container, gen) {
  const probeBtn = h("button", {
    class: "btn btn-small",
    type: "button",
    text: "Probe phone devices",
  });
  container.append(
    viewHeader(
      "Seats",
      "Per-seat inventory from GET /v1/seats. vnc_url is masked by default — treat revealed links as secrets. Guarded session actions appear for seats with a session_id.",
      h("div", { class: "button-row" }, probeBtn, refreshButton())
    )
  );
  container.append(
    h("p", {
      class: "muted small",
      text: "Load and Refresh call ?device_status=0 to avoid ADB probing. “Probe phone devices” calls ?device_status=1 (live ADB check per phone seat). Recycle hard-wipes and frees the seat; watch-control arm/disable is desktop-only and view-only stays the default.",
    })
  );
  const statusNote = h("p", { class: "muted small", text: "" });
  const tableHost = h("div", { class: "table-host" });
  container.append(statusNote, tableHost);

  let lastProbe = false;
  const seatHandlers = {
    onRecycle: (seat) => openRecycleSessionModal(seat, { reload: () => load(lastProbe), gen }),
    onArmWatchControl: (seat) =>
      openArmWatchControlModal(seat, { reload: () => load(lastProbe), gen }),
    onDisableWatchControl: (seat) =>
      openDisableWatchControlModal(seat, { reload: () => load(lastProbe) }),
  };

  async function load(probe) {
    lastProbe = probe;
    if (gen !== viewGeneration) return null;
    clearBanner();
    probeBtn.disabled = true;
    clear(tableHost);
    tableHost.append(h("p", { class: "muted", text: "Loading seats…" }));
    statusNote.textContent = "";
    let data;
    try {
      const out = await getJson(`/v1/seats?device_status=${probe ? 1 : 0}`);
      data = out.data;
    } catch (err) {
      if (gen !== viewGeneration) return null;
      probeBtn.disabled = false;
      clear(tableHost);
      tableHost.append(errorPanel(err));
      showBanner(describeError(err));
      return false;
    }
    if (gen !== viewGeneration) return null;
    probeBtn.disabled = false;
    const seats = Array.isArray(data && data.seats) ? data.seats.filter(isObject) : [];
    statusNote.textContent =
      `${seats.length} seat${seats.length === 1 ? "" : "s"} visible to your token · ` +
      `${probe ? "live ADB probe included (device_status=1)" : "device status not probed (device_status=0)"} · ` +
      `loaded ${new Date().toLocaleTimeString()}`;
    clear(tableHost);
    if (!seats.length) {
      tableHost.append(emptyState("No seats visible to this token."));
      return true;
    }
    const rows = seats.map((seat) => seatRow(seat, seatHandlers));
    tableHost.append(
      buildTable(
        [
          "Seat",
          "Kind",
          "State",
          "Session",
          "Agent",
          "Job",
          "Expires",
          "Actions",
          "Details",
          "Watch (vnc_url)",
        ],
        rows
      )
    );
    return true;
  }

  probeBtn.addEventListener("click", () => {
    load(true);
  });
  await load(false);
}

/* ------------------------------------------------------------------ */
/* Workspaces                                                          */
/* ------------------------------------------------------------------ */

function seatStateSummary(seatState) {
  if (!isObject(seatState)) return "—";
  const parts = [];
  if (typeof seatState.bytes === "number") parts.push(formatBytes(seatState.bytes));
  if (seatState.partial === true) parts.push("partial");
  if (typeof seatState.format_version === "number") parts.push(`v${seatState.format_version}`);
  return parts.length ? parts.join(" · ") : "present";
}

function workspaceIdLink(id) {
  if (typeof id !== "string" || !id) return h("span", { class: "muted" }, "—");
  return h(
    "a",
    { href: `#/workspaces/${encodeURIComponent(id)}`, class: "mono code-wrap" },
    id
  );
}

async function renderWorkspaces(container, gen) {
  container.append(
    viewHeader(
      "Workspaces",
      "Durable workspaces visible to your token.",
      refreshButton()
    )
  );
  container.append(
    h("p", {
      class: "muted small",
      text: "GET /v1/workspaces returns up to 100 most recent workspaces by default (API limit 1–1000; pass ?limit= to the API for more).",
    })
  );
  const content = h("div", { class: "stack" });
  content.append(h("p", { class: "muted", text: "Loading workspaces…" }));
  container.append(content);

  let data;
  try {
    const out = await getJson("/v1/workspaces");
    data = out.data;
  } catch (err) {
    if (gen !== viewGeneration) return;
    clear(content);
    content.append(errorPanel(err));
    showBanner(describeError(err));
    return;
  }
  if (gen !== viewGeneration) return;
  clear(content);
  const list = Array.isArray(data && data.workspaces) ? data.workspaces.filter(isObject) : [];
  const card = h("section", { class: "card" });
  card.append(h("h2", { text: `Workspaces (${list.length})` }));
  if (!list.length) {
    card.append(emptyState("No workspaces visible to this token."));
  } else {
    const rows = list.map((ws) => [
      workspaceIdLink(ws.id),
      dash(ws.label),
      formatBytes(ws.bytes),
      ws.artifact_count,
      seatStateSummary(ws.seat_state),
      formatDateTime(ws.created_at),
      formatDateTime(ws.expires_at),
    ]);
    card.append(
      buildTable(
        ["Workspace", "Label", "Bytes", "Artifacts", "seat_state", "Created", "Expires"],
        rows
      )
    );
  }
  content.append(card);
}

async function renderWorkspaceDetail(container, gen, workspaceId) {
  const back = h("a", { href: "#/workspaces", class: "btn btn-small", text: "← Workspaces" });
  let loadedLabel = "";
  const forkBtn = h("button", {
    class: "btn btn-small btn-primary",
    type: "button",
    text: "Fork workspace",
  });
  forkBtn.addEventListener("click", () => openForkWorkspaceModal(workspaceId, { gen }));
  const deleteBtn = h("button", {
    class: "btn btn-small btn-danger",
    type: "button",
    text: "Delete workspace",
  });
  deleteBtn.addEventListener("click", () =>
    openDeleteWorkspaceModal(workspaceId, loadedLabel, { gen })
  );
  container.append(
    viewHeader(
      "Workspace",
      "Manifest, profile-snapshot metadata, and artifacts. Artifact bytes are downloaded with your Bearer token via fetch → Blob.",
      h("div", { class: "button-row" }, back, forkBtn, deleteBtn, refreshButton())
    )
  );
  const idLine = h("p", { class: "muted small" }, "Workspace id: ");
  idLine.append(h("code", { class: "mono code-wrap" }, String(workspaceId)));
  container.append(idLine);
  container.append(
    h("p", {
      class: "muted small",
      text: "Fork creates a new workspace copying all artifacts and the seat-state profile snapshot blob (original unchanged). Delete permanently removes the workspace and its blobs and requires typing the workspace id.",
    })
  );

  const content = h("div", { class: "stack" });
  content.append(h("p", { class: "muted", text: "Loading workspace…" }));
  container.append(content);

  const encodedId = encodeURIComponent(workspaceId);
  const [metaR, artsR] = await Promise.allSettled([
    getJson(`/v1/workspaces/${encodedId}`),
    getJson(`/v1/workspaces/${encodedId}/artifacts`),
  ]);
  if (gen !== viewGeneration) return;
  clear(content);

  const failures = [metaR, artsR].filter((r) => r.status === "rejected").map((r) => r.reason);
  const authFailure = failures.find(
    (e) => e instanceof ApiError && (e.status === 401 || e.status === 403)
  );
  if (failures.length) showBanner(describeError(authFailure || failures[0]));

  const metaCard = h("section", { class: "card" });
  metaCard.append(h("h2", { text: "Workspace" }));
  if (metaR.status === "fulfilled") {
    const meta = isObject(metaR.value.data) ? metaR.value.data : {};
    if (typeof meta.label === "string") loadedLabel = meta.label;
    metaCard.append(
      kvList([
        ["id", meta.id],
        ["label", meta.label],
        ["bytes", formatBytes(meta.bytes)],
        ["max bytes", formatBytes(meta.max_bytes)],
        ["artifacts", meta.artifact_count],
        ["created", formatDateTime(meta.created_at)],
        ["updated", formatDateTime(meta.updated_at)],
        ["expires", formatDateTime(meta.expires_at)],
        ["forked from", meta.forked_from],
      ])
    );
  } else {
    metaCard.append(errorPanel(metaR.reason));
  }

  const seatStateCard = h("section", { class: "card" });
  seatStateCard.append(h("h2", { text: "Profile snapshot (seat_state)" }));
  seatStateCard.append(
    h("p", {
      class: "muted small",
      text: "Metadata only — the snapshot blob is never served by the API, and .seat-state/... artifact paths are never fetched.",
    })
  );
  if (metaR.status === "fulfilled") {
    const meta = isObject(metaR.value.data) ? metaR.value.data : {};
    if (isObject(meta.seat_state)) {
      const ss = meta.seat_state;
      seatStateCard.append(
        kvList([
          ["file", ss.file],
          ["bytes", formatBytes(ss.bytes)],
          ["sha256", mono(ss.sha256)],
          ["partial", ss.partial === true ? "yes" : "no"],
          ["format version", ss.format_version],
          ["created", formatDateTime(ss.created_at)],
        ])
      );
    } else {
      seatStateCard.append(emptyState("No profile snapshot stored."));
    }
  } else {
    seatStateCard.append(errorPanel(metaR.reason));
  }

  const artsCard = h("section", { class: "card" });
  artsCard.append(h("h2", { text: "Artifacts" }));
  if (artsR.status === "fulfilled") {
    const data = isObject(artsR.value.data) ? artsR.value.data : {};
    const artifacts = Array.isArray(data.artifacts) ? data.artifacts.filter(isObject) : [];
    artsCard.append(
      h("p", {
        class: "muted small",
        text:
          `Usage ${formatBytes(data.bytes)}` +
          (data.max_bytes !== undefined && data.max_bytes !== null
            ? ` of ${formatBytes(data.max_bytes)}`
            : "") +
          `. Downloads fetch the full artifact into browser memory (no Range streaming).`,
      })
    );
    if (!artifacts.length) {
      artsCard.append(emptyState("No artifacts stored in this workspace."));
    } else {
      const rows = artifacts.map((art) => {
        const artifactPath = typeof art.path === "string" ? art.path : "";
        if (!artifactPath || isSeatStatePath(artifactPath)) {
          return [
            mono(artifactPath),
            formatBytes(art.bytes),
            dash(art.content_type),
            h("span", { class: "muted small", text: "reserved — not downloadable" }),
          ];
        }
        const btn = h("button", { class: "btn btn-small", type: "button", text: "Download" });
        btn.addEventListener("click", () => {
          downloadArtifact(workspaceId, artifactPath, btn, gen);
        });
        return [mono(artifactPath), formatBytes(art.bytes), dash(art.content_type), btn];
      });
      artsCard.append(buildTable(["Path", "Size", "Content type", "Download"], rows));
    }
  } else {
    artsCard.append(errorPanel(artsR.reason));
  }

  content.append(metaCard, seatStateCard, artsCard);
}

async function downloadArtifact(workspaceId, artifactPath, button, gen) {
  if (isSeatStatePath(artifactPath)) {
    showBanner("Refusing to fetch reserved .seat-state blob path.");
    return;
  }
  const encodedPath = encodeArtifactPath(artifactPath);
  if (!encodedPath) {
    showBanner("Artifact path is empty.");
    return;
  }
  const original = button.textContent;
  button.disabled = true;
  button.textContent = "Downloading…";
  try {
    const blob = await getBlob(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/artifacts/${encodedPath}`
    );
    if (gen !== viewGeneration) return;
    triggerDownload(blob, basename(artifactPath) || "artifact");
    button.textContent = "Downloaded";
  } catch (err) {
    if (gen !== viewGeneration) return;
    button.textContent = "Failed";
    showBanner(describeError(err));
  } finally {
    if (gen === viewGeneration) {
      window.setTimeout(() => {
        button.disabled = false;
        button.textContent = original;
      }, 1200);
    } else {
      button.disabled = false;
    }
  }
}

/* ------------------------------------------------------------------ */
/* Recordings                                                          */
/* ------------------------------------------------------------------ */

function recordingIdLink(id) {
  if (typeof id !== "string" || !id) return h("span", { class: "muted" }, "—");
  return h(
    "a",
    { href: `#/recordings/${encodeURIComponent(id)}`, class: "mono code-wrap" },
    id
  );
}

async function renderRecordings(container, gen) {
  container.append(
    viewHeader(
      "Recordings",
      "Recording journals visible to your token.",
      refreshButton()
    )
  );
  container.append(
    h("p", {
      class: "muted small",
      text: "GET /v1/recordings returns up to 100 most recent journals by default (API limit 1–1000; pass ?limit=, ?job_id=, ?kind= to the API for more).",
    })
  );
  const content = h("div", { class: "stack" });
  content.append(h("p", { class: "muted", text: "Loading recordings…" }));
  container.append(content);

  let data;
  try {
    const out = await getJson("/v1/recordings");
    data = out.data;
  } catch (err) {
    if (gen !== viewGeneration) return;
    clear(content);
    content.append(errorPanel(err));
    showBanner(describeError(err));
    return;
  }
  if (gen !== viewGeneration) return;
  clear(content);
  const list = Array.isArray(data && data.recordings) ? data.recordings.filter(isObject) : [];
  const card = h("section", { class: "card" });
  card.append(h("h2", { text: `Recordings (${list.length})` }));
  if (!list.length) {
    card.append(emptyState("No recordings visible to this token."));
  } else {
    const rows = list.map((rec) => [
      recordingIdLink(rec.session_id),
      dash(rec.kind),
      mono(rec.seat_id),
      dash(rec.agent_id),
      mono(rec.job_id),
      formatDateTime(rec.started_at),
      formatDateTime(rec.ended_at),
      formatDateTime(rec.expires_at),
      rec.event_count,
      rec.has_video === true ? "yes" : "no",
    ]);
    card.append(
      buildTable(
        [
          "Session",
          "Kind",
          "Seat",
          "Agent",
          "Job",
          "Started",
          "Ended",
          "Expires",
          "Events",
          "Video",
        ],
        rows
      )
    );
  }
  content.append(card);
}

function recordingMetaCard(meta) {
  const card = h("section", { class: "card" });
  card.append(h("h2", { text: "Recording metadata" }));
  card.append(
    kvList([
      ["session", meta.session_id],
      ["kind", meta.kind],
      ["seat", meta.seat_id],
      ["agent", meta.agent_id],
      ["job", meta.job_id],
      ["tenant", meta.tenant_id],
      ["started", formatDateTime(meta.started_at)],
      ["ended", formatDateTime(meta.ended_at)],
      ["expires", formatDateTime(meta.expires_at)],
      ["events", meta.event_count],
    ])
  );
  return card;
}

function videoCard(sessionId, video, gen) {
  const card = h("section", { class: "card" });
  card.append(h("h2", { text: "Video" }));
  card.append(
    h("p", {
      class: "muted small",
      text: "Segments come from the recording manifest (video.segments). Selecting a segment fetches GET /v1/recordings/{id}/video?segment=N with your Bearer token into a Blob for playback. No Range streaming — large segments load fully into browser memory.",
    })
  );

  const rawSegments = video && Array.isArray(video.segments) ? video.segments.filter(isObject) : [];
  let segments = rawSegments
    .map((seg) => ({
      index: toNumber(seg.index),
      bytes: toNumber(seg.bytes),
      duration_ms: toNumber(seg.duration_ms),
      fps: toNumber(seg.fps),
    }))
    .filter((seg) => Number.isFinite(seg.index) && seg.index >= 1);
  if (!segments.length && video && video.available === true) {
    const rawIndex = toNumber(video.segment);
    segments = [
      {
        index: Number.isFinite(rawIndex) && rawIndex >= 1 ? rawIndex : 1,
        bytes: toNumber(video.bytes),
        duration_ms: toNumber(video.duration_ms),
        fps: toNumber(video.fps),
      },
    ];
  }
  // Keep one entry per index (latest definition wins), sorted ascending.
  const byIndex = new Map();
  for (const seg of segments) byIndex.set(seg.index, seg);
  segments = Array.from(byIndex.values()).sort((a, b) => a.index - b.index);

  if (!segments.length) {
    const reason =
      video && typeof video.error === "string" && video.error ? `: ${video.error}` : "";
    card.append(emptyState(`No video recorded for this session${reason}.`));
    return card;
  }

  if (video && video.available === false && typeof video.error === "string" && video.error) {
    card.append(
      h("p", { class: "muted small", text: `Video status: ${video.error}` })
    );
  }

  const latest = segments[segments.length - 1].index;
  const select = h("select", { id: "video-segment", "aria-label": "Video segment" });
  for (const seg of segments) {
    const bits = [`Segment ${seg.index}`];
    if (seg.index === latest) bits.push("(latest)");
    if (Number.isFinite(seg.duration_ms)) bits.push(formatDurationMs(seg.duration_ms));
    if (Number.isFinite(seg.bytes)) bits.push(formatBytes(seg.bytes));
    if (Number.isFinite(seg.fps) && seg.fps > 0) bits.push(`${seg.fps} fps`);
    select.append(h("option", { value: String(seg.index), text: bits.join(" · ") }));
  }
  select.value = String(latest);

  const controls = h("div", { class: "video-controls" });
  controls.append(h("label", { for: "video-segment", text: "Segment" }), select);
  const player = h("video", {
    class: "video-player",
    controls: true,
    preload: "metadata",
    playsinline: true,
  });
  const status = h("p", { class: "muted small", text: "" });
  card.append(controls, player, status);

  let currentUrl = null;
  let loadSeq = 0;

  async function loadSegment(index) {
    const mySeq = ++loadSeq;
    status.textContent = `Loading segment ${index}…`;
    if (currentUrl) {
      revokeUrl(currentUrl);
      currentUrl = null;
    }
    player.removeAttribute("src");
    select.disabled = true;
    try {
      const blob = await getBlob(
        `/v1/recordings/${encodeURIComponent(sessionId)}/video?segment=${encodeURIComponent(String(index))}`
      );
      if (gen !== viewGeneration || mySeq !== loadSeq) return;
      currentUrl = trackUrl(URL.createObjectURL(blob));
      player.src = currentUrl;
      const seg = segments.find((s) => s.index === Number(index));
      const bits = [`Segment ${index}`];
      if (seg && Number.isFinite(seg.duration_ms)) bits.push(formatDurationMs(seg.duration_ms));
      if (seg && Number.isFinite(seg.bytes)) bits.push(formatBytes(seg.bytes));
      bits.push(`Blob ${formatBytes(blob.size)}`);
      status.textContent = `${bits.join(" · ")}.`;
    } catch (err) {
      if (gen !== viewGeneration || mySeq !== loadSeq) return;
      const message = describeError(err);
      status.textContent = `Could not load segment ${index}: ${message}`;
      showBanner(message);
    } finally {
      if (gen === viewGeneration && mySeq === loadSeq) select.disabled = false;
    }
  }

  select.addEventListener("change", () => {
    const index = Number(select.value);
    if (Number.isFinite(index)) loadSegment(index);
  });
  loadSegment(latest);
  return card;
}

function framesCard(sessionId, events, gen) {
  const card = h("section", { class: "card" });
  const framed = events.filter(
    (event) => typeof event.frame === "string" && event.frame.trim() !== ""
  );
  card.append(h("h2", { text: `Frames (${framed.length})` }));
  card.append(
    h("p", {
      class: "muted small",
      text: "Thumbnails and downloads are fetched from GET /v1/recordings/{id}/frames/{name} with your Bearer token into Blob URLs.",
    })
  );
  if (!framed.length) {
    card.append(emptyState("No frames recorded for this session."));
    return card;
  }

  const grid = h("div", { class: "frame-grid" });
  card.append(grid);
  const tasks = [];

  for (const event of framed) {
    const framePath = event.frame.trim();
    const bare = framePath.replace(/^frames\//, "");
    const canFetch =
      bare.length > 0 &&
      !bare.includes("/") &&
      !bare.includes("\\") &&
      !bare.includes("..") &&
      /^[A-Za-z0-9._-]+$/.test(bare);

    const thumbHost = h("div", { class: "frame-thumb" });
    const placeholder = h("span", {
      class: "muted small",
      text: canFetch ? "Loading…" : "Unsupported frame path",
    });
    thumbHost.append(placeholder);

    const caption = h("figcaption", { class: "frame-caption" });
    const bits = [];
    if (event.seq !== undefined && event.seq !== null) bits.push(`#${event.seq}`);
    if (event.kind) bits.push(String(event.kind));
    if (event.ts) bits.push(formatDateTime(event.ts));
    caption.append(h("span", { class: "frame-title", text: bits.join(" · ") || "frame" }));
    caption.append(h("code", { class: "mono small code-wrap", text: framePath }));
    const downloadBtn = h("button", {
      class: "btn btn-small",
      type: "button",
      text: "Download",
    });
    caption.append(downloadBtn);
    if (!canFetch) downloadBtn.disabled = true;

    const figure = h("figure", { class: "frame-card" }, thumbHost, caption);
    grid.append(figure);
    if (!canFetch) continue;

    downloadBtn.addEventListener("click", () => {
      downloadFrame(sessionId, bare, basename(framePath) || bare, downloadBtn, gen);
    });

    tasks.push(async () => {
      try {
        const blob = await getBlob(
          `/v1/recordings/${encodeURIComponent(sessionId)}/frames/${encodeURIComponent(bare)}`
        );
        if (gen !== viewGeneration) return;
        const url = trackUrl(URL.createObjectURL(blob));
        const img = h("img", {
          class: "frame-img",
          src: url,
          alt: bits.length ? `Frame ${bits.join(" ")}` : "Frame",
        });
        clear(thumbHost);
        thumbHost.append(img);
      } catch (err) {
        if (gen !== viewGeneration) return;
        const code = err instanceof ApiError ? err.status || "network" : "error";
        placeholder.textContent = `Preview unavailable (${code})`;
      }
    });
  }

  // Load thumbnails in small batches so large journals don't flood the browser.
  (async () => {
    const batchSize = 4;
    for (let i = 0; i < tasks.length; i += batchSize) {
      if (gen !== viewGeneration) return;
      await Promise.all(tasks.slice(i, i + batchSize).map((task) => task()));
    }
  })();

  return card;
}

async function downloadFrame(sessionId, bare, filename, button, gen) {
  const original = button.textContent;
  button.disabled = true;
  button.textContent = "Downloading…";
  try {
    const blob = await getBlob(
      `/v1/recordings/${encodeURIComponent(sessionId)}/frames/${encodeURIComponent(bare)}`
    );
    if (gen !== viewGeneration) return;
    triggerDownload(blob, filename || bare || "frame.png");
    button.textContent = "Downloaded";
  } catch (err) {
    if (gen !== viewGeneration) return;
    button.textContent = "Failed";
    showBanner(describeError(err));
  } finally {
    if (gen === viewGeneration) {
      window.setTimeout(() => {
        button.disabled = false;
        button.textContent = original;
      }, 1200);
    } else {
      button.disabled = false;
    }
  }
}

function manifestCard(manifest) {
  const card = h("section", { class: "card" });
  card.append(h("h2", { text: "Manifest JSON" }));
  card.append(
    h("p", {
      class: "muted small",
      text: "Full GET /v1/recordings/{id} manifest (collapsed).",
    })
  );
  let text = "";
  try {
    text = JSON.stringify(manifest, null, 2);
  } catch (_) {
    text = "(manifest could not be serialized)";
  }
  const details = h("details", { class: "manifest" });
  details.append(h("summary", { text: "Show manifest JSON" }), h("pre", { class: "manifest-pre", text }));
  card.append(details);
  return card;
}

async function renderRecordingDetail(container, gen, sessionId) {
  const back = h("a", { href: "#/recordings", class: "btn btn-small", text: "← Recordings" });
  container.append(
    viewHeader(
      "Recording",
      "Manifest, frames, and video segments. Frames and video are fetched with your Bearer token into Blob URLs.",
      h("div", { class: "button-row" }, back, refreshButton())
    )
  );
  const idLine = h("p", { class: "muted small" }, "Recording id: ");
  idLine.append(h("code", { class: "mono code-wrap" }, String(sessionId)));
  container.append(idLine);

  const content = h("div", { class: "stack" });
  content.append(h("p", { class: "muted", text: "Loading recording…" }));
  container.append(content);

  let manifest;
  try {
    const out = await getJson(`/v1/recordings/${encodeURIComponent(sessionId)}`);
    manifest = out.data;
  } catch (err) {
    if (gen !== viewGeneration) return;
    clear(content);
    content.append(errorPanel(err));
    showBanner(describeError(err));
    return;
  }
  if (gen !== viewGeneration) return;
  clear(content);

  const doc = isObject(manifest) ? manifest : {};
  const meta = isObject(doc.meta) ? doc.meta : {};
  const events = Array.isArray(doc.events) ? doc.events.filter(isObject) : [];
  const video = isObject(doc.video) ? doc.video : null;

  content.append(
    recordingMetaCard(meta),
    videoCard(sessionId, video, gen),
    framesCard(sessionId, events, gen),
    manifestCard(doc)
  );
}

/* ------------------------------------------------------------------ */
/* Guarded actions (confirm dialogs / modal flows)                     */
/* ------------------------------------------------------------------ */

function openForkWorkspaceModal(workspaceId, { gen } = {}) {
  const labelInput = h("input", {
    id: "fork-label",
    type: "text",
    maxlength: "200",
    autocomplete: "off",
    spellcheck: "false",
    placeholder: "Optional label for the new workspace",
  });
  const content = [
    h("p", {
      text: `Fork workspace ${workspaceId}? The gateway creates a new workspace id with an eager copy of all artifacts and the seat-state profile snapshot blob. The original workspace is unchanged.`,
    }),
    h(
      "div",
      { class: "field" },
      h("label", { for: "fork-label", text: "New label (optional)" }),
      labelInput
    ),
    h("p", {
      class: "muted small",
      text: "Leave the label empty to let the gateway name it “fork of …”. Errors shown here: 404 not found, 413 workspace quota exceeded, 400 invalid label.",
    }),
  ];
  openDialog({
    title: "Fork workspace",
    content,
    confirmLabel: "Fork workspace",
    confirmClass: "btn btn-primary",
    pendingLabel: "Forking…",
    initialFocus: labelInput,
    onConfirm: async () => {
      const rawLabel = (labelInput.value || "").trim();
      const body = rawLabel ? { label: rawLabel } : {};
      const out = await sendJson(
        `/v1/workspaces/${encodeURIComponent(workspaceId)}/fork`,
        { method: "POST", body }
      );
      if (typeof gen === "number" && gen !== viewGeneration) return;
      const meta = isObject(out.data) ? out.data : {};
      const newId = typeof meta.id === "string" && meta.id ? meta.id : "";
      if (newId) {
        flashAndNavigate(
          `#/workspaces/${encodeURIComponent(newId)}`,
          `Forked workspace ${workspaceId} → ${newId}.`
        );
      } else {
        flashAndNavigate("#/workspaces", `Workspace ${workspaceId} forked.`);
      }
    },
  });
}

function openDeleteWorkspaceModal(workspaceId, workspaceLabel, { gen } = {}) {
  const confirmInput = h("input", {
    id: "delete-confirm-id",
    type: "text",
    autocomplete: "off",
    autocapitalize: "off",
    spellcheck: "false",
    placeholder: "Type the workspace id",
  });
  const content = [
    h("p", {
      class: "modal-warning",
      text: "This permanently deletes the workspace. All artifacts and the seat-state profile snapshot blob are removed, TTL cleanup will not retain a copy, and this cannot be undone.",
    }),
    kvList([
      ["Workspace id", mono(workspaceId)],
      ["Label", workspaceLabel || "—"],
    ]),
    h(
      "div",
      { class: "field" },
      h("label", { for: "delete-confirm-id", text: "Type the exact workspace id to confirm" }),
      confirmInput
    ),
    h("p", {
      class: "muted small",
      text: "The Delete button stays disabled until the typed id matches exactly. Errors shown here: 404 not found / already deleted.",
    }),
  ];
  openDialog({
    title: "Delete workspace",
    content,
    confirmLabel: "Delete workspace",
    confirmClass: "btn btn-danger",
    pendingLabel: "Deleting…",
    initialFocus: confirmInput,
    isConfirmDisabled: () => confirmInput.value.trim() !== workspaceId,
    onMount: (ctrl) => {
      confirmInput.addEventListener("input", () => ctrl.updateConfirm());
    },
    onConfirm: async () => {
      const out = await sendJson(`/v1/workspaces/${encodeURIComponent(workspaceId)}`, {
        method: "DELETE",
      });
      if (typeof gen === "number" && gen !== viewGeneration) return;
      const doc = isObject(out.data) ? out.data : {};
      if (doc.ok === false) {
        throw new ApiError(200, extractDetail(doc) || "Gateway did not confirm the delete.");
      }
      flashAndNavigate("#/workspaces", `Deleted workspace ${workspaceId}.`);
    },
  });
}

function openRecycleSessionModal(seat, { reload, gen } = {}) {
  const sessionId = typeof seat.session_id === "string" ? seat.session_id : "";
  if (!sessionId) return;
  const content = [
    h("p", {
      class: "modal-warning",
      text: "Recycling hard-wipes the worker profile (Firefox state is reset), finalizes any active recording/video, revokes the watch view token and any armed control, and frees the seat immediately.",
    }),
    h("p", {
      text: "Durable workspaces survive. If preserve_state is enabled for this lease, an export is attempted; the result reports seat_state_exported and seat_state_error.",
    }),
    kvList([
      ["Seat", mono(seat.id)],
      ["Kind", dash(seat.kind)],
      ["State", stateBadge(seat.state)],
      ["Session", mono(sessionId)],
    ]),
    h("p", {
      class: "muted small",
      text: "No preserve_state override is sent — the lease's own setting applies. Errors shown here: 404 session not found or expired.",
    }),
  ];
  openDialog({
    title: "Recycle session",
    content,
    confirmLabel: "Recycle session",
    confirmClass: "btn btn-danger",
    pendingLabel: "Recycling…",
    onConfirm: async () => {
      const out = await sendJson(`/v1/sessions/${encodeURIComponent(sessionId)}/recycle`, {
        method: "POST",
        body: {},
      });
      if (typeof gen === "number" && gen !== viewGeneration) return;
      const doc = isObject(out.data) ? out.data : {};
      openRecycleResultModal(seat, sessionId, doc);
      if (typeof reload === "function") reload();
    },
  });
}

function openRecycleResultModal(seat, sessionId, doc) {
  const rows = [
    ["Seat", mono(seat.id)],
    ["Session", mono(sessionId)],
    ["Recycled", doc.recycled === true ? "yes" : doc.recycled === false ? "no" : "—"],
  ];
  if (Object.prototype.hasOwnProperty.call(doc, "seat_state_exported")) {
    rows.push([
      "seat_state_exported",
      doc.seat_state_exported === true
        ? "yes"
        : doc.seat_state_exported === false
          ? "no"
          : dash(doc.seat_state_exported),
    ]);
  } else {
    rows.push(["seat_state export", "not attempted"]);
  }
  if (doc.seat_state_error) rows.push(["seat_state_error", String(doc.seat_state_error)]);
  const content = [
    h("p", { text: "Seat recycling finished. The seats table has been refreshed." }),
    kvList(rows),
  ];
  if (doc.seat_state_exported === false) {
    content.push(
      h("p", {
        class: "modal-warning",
        text: "Profile snapshot export failed; any previously stored snapshot was left unchanged. The seat was still freed.",
      })
    );
  }
  openDialog({
    title: "Session recycled",
    content,
    confirmLabel: "Close",
    confirmClass: "btn btn-primary",
    hideCancel: true,
  });
}

function openArmWatchControlModal(seat, { reload, gen } = {}) {
  const sessionId = typeof seat.session_id === "string" ? seat.session_id : "";
  if (!sessionId) return;
  const ttlInput = h("input", {
    id: "arm-ttl",
    type: "number",
    min: "30",
    max: "3600",
    step: "1",
    inputmode: "numeric",
    value: "300",
  });
  const content = [
    h("p", {
      class: "modal-warning",
      text: "Arming issues a one-time watch-control code. It does NOT enable interaction by itself: the Watch overlay stays view-only until a human enters the code in Take control.",
    }),
    h("p", {
      text: "The code is returned once and shown in this dialog only — it is not saved or reloaded. Entering it activates interaction for the TTL below (single-use, re-arm to re-enable, capped by lease expiry).",
    }),
    kvList([
      ["Seat", mono(seat.id)],
      ["State", stateBadge(seat.state)],
      ["Session", mono(sessionId)],
    ]),
    h(
      "div",
      { class: "field" },
      h("label", { for: "arm-ttl", text: "Control TTL in seconds (30–3600, default 300)" }),
      ttlInput
    ),
    h("p", {
      class: "muted small",
      text: "Errors shown here: 400 desktop-only, 404 lease not found/expired, 502 worker push failed (fail-closed; retry or disable).",
    }),
  ];
  openDialog({
    title: "Arm watch-control",
    content,
    confirmLabel: "Arm code",
    confirmClass: "btn btn-primary",
    pendingLabel: "Arming…",
    initialFocus: ttlInput,
    onConfirm: async () => {
      const raw = String(ttlInput.value || "").trim();
      if (!/^\d+$/.test(raw)) {
        throw new Error("TTL must be a whole number of seconds between 30 and 3600.");
      }
      const ttlSec = Number(raw);
      if (!Number.isSafeInteger(ttlSec) || ttlSec < 30 || ttlSec > 3600) {
        throw new Error("TTL must be a whole number of seconds between 30 and 3600.");
      }
      const out = await sendJson(
        `/v1/sessions/${encodeURIComponent(sessionId)}/watch-control`,
        { method: "POST", body: { enabled: true, ttl_sec: ttlSec } }
      );
      if (typeof gen === "number" && gen !== viewGeneration) return;
      const doc = isObject(out.data) ? out.data : {};
      const code = typeof doc.control_code === "string" ? doc.control_code : "";
      if (!code) {
        throw new Error(
          "Gateway did not return a one-time control code. Check the seats table; use Disable watch-control then re-arm if needed."
        );
      }
      openControlCodeModal(seat, sessionId, doc, code);
      if (typeof reload === "function") reload();
    },
  });
}

function openControlCodeModal(seat, sessionId, doc, code) {
  const codeEl = h("code", { class: "mono control-code code-wrap", text: code });
  const copyBtn = h("button", { class: "btn btn-small", type: "button", text: "Copy code" });
  const copyStatus = h("span", {
    class: "muted small",
    role: "status",
    "aria-live": "polite",
    text: "",
  });
  copyBtn.addEventListener("click", async () => {
    try {
      await copyText(code);
      copyBtn.textContent = "Copied";
      copyStatus.textContent = "Code copied to clipboard.";
    } catch (_) {
      copyBtn.textContent = "Copy failed";
      copyStatus.textContent = "Browser blocked clipboard access — select the code and copy it manually.";
    }
    window.setTimeout(() => {
      copyBtn.textContent = "Copy code";
    }, 1600);
  });

  const content = [
    h("p", {
      class: "modal-warning",
      text: "Shown once — this code is not saved or reloaded. Closing this dialog discards it. Enter it in the Watch overlay's Take control; view-only remains the default until you do.",
    }),
    h(
      "div",
      { class: "control-code-box" },
      h("span", { class: "muted small", text: "One-time watch-control code" }),
      codeEl,
      h("div", { class: "button-row" }, copyBtn, copyStatus)
    ),
    kvList([
      ["Seat", mono(seat.id)],
      ["Session", mono(doc.session_id || sessionId)],
      ["Status", doc.enabled === true ? "armed (not active until entered)" : "armed"],
      ["expires_at (control cap)", expiryText(doc.expires_at)],
      ["code_expires_at", expiryText(doc.code_expires_at)],
      ["ttl_sec", doc.ttl_sec !== undefined && doc.ttl_sec !== null ? `${doc.ttl_sec} s` : "—"],
    ]),
  ];
  openDialog({
    title: "Watch-control code (one-time)",
    content,
    confirmLabel: "Close",
    confirmClass: "btn btn-primary",
    hideCancel: true,
    onClose: () => {
      codeEl.textContent = "";
    },
  });
}

function openDisableWatchControlModal(seat, { reload } = {}) {
  const sessionId = typeof seat.session_id === "string" ? seat.session_id : "";
  if (!sessionId) return;
  const content = [
    h("p", {
      text: "Disable watch control for this lease? Any armed one-time code is revoked and active interaction is turned off — the Watch overlay returns to view-only. The lease and its watch view token are not ended.",
    }),
    kvList([
      ["Seat", mono(seat.id)],
      ["Session", mono(sessionId)],
      ["Control code expires", expiryText(seat.vnc_control_code_expires_at)],
      ["Control until", expiryText(seat.vnc_control_until)],
    ]),
  ];
  openDialog({
    title: "Disable watch-control",
    content,
    confirmLabel: "Disable watch-control",
    confirmClass: "btn btn-danger",
    pendingLabel: "Disabling…",
    onConfirm: async (ctrl) => {
      const out = await sendJson(
        `/v1/sessions/${encodeURIComponent(sessionId)}/watch-control`,
        { method: "POST", body: { enabled: false } }
      );
      const doc = isObject(out.data) ? out.data : {};
      if (doc.ok === false) {
        throw new ApiError(200, extractDetail(doc) || "Gateway did not confirm watch-control disable.");
      }
      ctrl.close();
      const refreshed = typeof reload === "function" ? await reload() : null;
      if (refreshed === true) {
        showBanner(
          `Watch control disabled for session ${sessionId}. Watch view-only is restored.`,
          "info"
        );
      }
    },
  });
}

/* ------------------------------------------------------------------ */
/* Init                                                                */
/* ------------------------------------------------------------------ */

function init() {
  const origin = window.location.origin;
  const originEl = document.getElementById("origin");
  if (originEl) originEl.textContent = origin;
  const loginOrigin = document.getElementById("login-origin");
  if (loginOrigin) loginOrigin.textContent = origin;

  loginForm.addEventListener("submit", (event) => {
    event.preventDefault();
    verifyTokenAndEnter();
  });
  signOutButton.addEventListener("click", () => signOut());
  window.addEventListener("hashchange", () => {
    if (state.token) renderRoute();
  });

  state.token = readStoredToken();
  if (state.token) {
    enterApp();
  } else {
    loginPanel.hidden = false;
    view.hidden = true;
    nav.hidden = true;
    signOutButton.hidden = true;
  }
}

init();
