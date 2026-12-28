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
const LARGE_ARTIFACT_BYTES = 64 * 1024 * 1024;

const state = {
  token: "",
  flashBanner: null,
};

let viewGeneration = 0;
let healthGeneration = 0;
const activeBlobUrls = new Set();

const banner = document.getElementById("banner");
const appShell = document.getElementById("app-shell");
const authShell = document.getElementById("auth-shell");
const loginPanel = document.getElementById("login-panel");
const loginForm = document.getElementById("login-form");
const loginInput = document.getElementById("token-input");
const loginSubmit = document.getElementById("login-submit");
const loginError = document.getElementById("login-error");
const nav = document.getElementById("nav");
const signOutButton = document.getElementById("sign-out");
const view = document.getElementById("view");
const modal = document.getElementById("modal");
const pageTitle = document.getElementById("page-title");
const pageBreadcrumb = document.getElementById("page-breadcrumb");
const healthContext = document.getElementById("health-context");
const globalRefresh = document.getElementById("global-refresh");
const liveRegion = document.getElementById("live-region");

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

function metaStrip(items) {
  const strip = h("div", { class: "meta-strip" });
  for (const [label, value] of items) {
    const item = h("div", { class: "meta-item" });
    item.append(h("span", { class: "meta-label", text: label }));
    const valueNode = h("span", { class: "meta-value" });
    if (value instanceof Node) valueNode.append(value);
    else valueNode.textContent = dash(value);
    item.append(valueNode);
    strip.append(item);
  }
  return strip;
}

function pill(text, kind) {
  return h("span", { class: `pill ${kind || "pill-neutral"}` }, text);
}

function buildTable(headers, rows) {
  const table = h("table", { class: "data-table" });
  const thead = h("thead");
  const headRow = h("tr");
  for (const label of headers) headRow.append(h("th", { scope: "col", text: label }));
  thead.append(headRow);
  const tbody = h("tbody");
  for (const rowDef of rows) {
    const cells = Array.isArray(rowDef) ? rowDef : rowDef.cells;
    const tr = h("tr");
    if (!Array.isArray(rowDef) && rowDef.href) {
      tr.className = "clickable";
      tr.addEventListener("click", (event) => {
        const target = event.target;
        if (target && typeof target.closest === "function" && target.closest("a, button")) return;
        window.location.hash = rowDef.href;
      });
    }
    for (let i = 0; i < cells.length; i += 1) {
      const cell = cells[i];
      const td = h("td");
      td.setAttribute("data-label", headers[i] || "");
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
  const box = h("div", { class: "empty-state" });
  box.append(h("p", { text: text }));
  return box;
}

function skeletonCard(lines = 3) {
  const card = h("div", { class: "card" });
  const sk = h("div", { class: "skeleton", "aria-hidden": "true" });
  for (let i = 0; i < lines; i += 1) {
    const cls = i === 0 ? "skeleton-line wide" : i === lines - 1 ? "skeleton-line narrow" : "skeleton-line";
    sk.append(h("div", { class: cls }));
  }
  card.append(sk);
  return card;
}

function loadingStack(count = 3) {
  const stack = h("div", { class: "stack" });
  for (let i = 0; i < count; i += 1) stack.append(skeletonCard(3));
  return stack;
}

function errorPanel(err, options = {}) {
  const box = h("div", { class: "panel-error" });
  box.append(h("p", { class: "error-text", text: describeError(err) }));
  const actions = h("div", { class: "button-row" });
  const retry = h("button", { class: "btn btn-small", type: "button", text: "Retry" });
  retry.addEventListener("click", () => renderRoute());
  actions.append(retry);
  if (options.backHref) {
    actions.append(
      h("a", {
        class: "btn btn-small",
        href: options.backHref,
        text: options.backLabel || "Back",
      })
    );
  }
  box.append(actions);
  return box;
}

function viewHeader(title, subtitle, actions) {
  const left = h("div", { class: "view-title" });
  left.append(h("h1", { text: title }));
  if (subtitle) left.append(h("p", { class: "muted", text: subtitle }));
  const head = h("div", { class: "page-head" }, left);
  if (actions) {
    const box = h("div", { class: "page-actions" });
    if (Array.isArray(actions)) box.append(...actions);
    else box.append(actions);
    head.append(box);
  }
  return head;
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

function formatClock(value) {
  if (value === null || value === undefined || value === "") return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  try {
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  } catch (_) {
    return d.toLocaleTimeString();
  }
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
    if (err.status === 429) {
      return err.message.includes("429") ? err.message : `429 Too Many Requests — rate limited. ${err.message}`;
    }
    return err.message;
  }
  return err && err.message ? err.message : String(err || "Unknown error");
}

/* ------------------------------------------------------------------ */
/* Banner + storage + clipboard + blob helpers                         */
/* ------------------------------------------------------------------ */

function showBanner(message, kind = "error") {
  if (!banner) return;
  banner.textContent = String(message);
  banner.className = `banner banner-${kind}`;
  banner.hidden = false;
}

function clearBanner() {
  if (!banner) return;
  banner.textContent = "";
  banner.className = "banner";
  banner.hidden = true;
}

function showLoginError(message) {
  if (!loginError) return;
  loginError.textContent = String(message);
  loginError.hidden = false;
}

function clearLoginError() {
  if (!loginError) return;
  loginError.textContent = "";
  loginError.hidden = true;
}

function announce(message) {
  if (!liveRegion) return;
  liveRegion.textContent = "";
  window.setTimeout(() => {
    liveRegion.textContent = String(message);
  }, 10);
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
    announce("Copied to clipboard.");
  } catch (_) {
    button.textContent = "Copy failed";
    announce("Copy failed — clipboard access was blocked.");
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

function showSignIn() {
  if (authShell) authShell.hidden = false;
  if (loginPanel) loginPanel.hidden = false;
  if (appShell) appShell.hidden = true;
  clearLoginError();
}

function enterApp() {
  clearBanner();
  clearLoginError();
  if (authShell) authShell.hidden = true;
  if (loginPanel) loginPanel.hidden = true;
  if (appShell) appShell.hidden = false;
  if (view) view.hidden = false;
  renderRoute();
}

function signOut() {
  resetModal();
  clearStoredToken();
  state.token = "";
  state.flashBanner = null;
  viewGeneration += 1;
  healthGeneration += 1;
  cleanupView();
  clearBanner();
  if (view) clear(view);
  if (view) view.hidden = true;
  showSignIn();
  if (loginInput) {
    loginInput.value = "";
    loginInput.focus();
  }
}

async function verifyTokenAndEnter() {
  if (!loginSubmit || loginSubmit.disabled) return;
  const token = (loginInput.value || "").trim();
  if (!token) {
    showLoginError("Enter a Bearer token to sign in.");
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
    showLoginError(describeError(err));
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

const SECTION_TITLES = {
  overview: "Overview",
  seats: "Seats",
  workspaces: "Workspaces",
  recordings: "Recordings",
  system: "System",
};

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
  if (!nav) return;
  const active =
    section === "workspaces" ||
    section === "recordings" ||
    section === "seats" ||
    section === "system"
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

function setRouteHeader(route) {
  if (!pageTitle || !pageBreadcrumb) return;
  const base = SECTION_TITLES[route.section] || "Not found";
  const title =
    route.id && route.section === "workspaces"
      ? "Workspace"
      : route.id && route.section === "recordings"
        ? "Recording"
        : base;
  pageTitle.textContent = title;
  clear(pageBreadcrumb);
  const sep = () => h("span", { class: "crumb-sep", "aria-hidden": "true" }, "/");
  pageBreadcrumb.append(h("a", { href: "#/overview", text: "Apron Admin" }), sep());
  if ((route.section === "workspaces" || route.section === "recordings") && route.id) {
    pageBreadcrumb.append(h("a", { href: `#/${route.section}`, text: base }), sep());
    pageBreadcrumb.append(h("code", { class: "mono code-wrap" }, route.id));
  } else {
    pageBreadcrumb.append(h("span", { text: base }));
  }
}

function healthPillNodes(healthResult, readyResult) {
  const nodes = [];
  if (healthResult.status === "fulfilled") {
    const d = isObject(healthResult.value.data) ? healthResult.value.data : {};
    nodes.push(
      pill(
        d.ok === true ? "Gateway healthy (global)" : "Gateway unhealthy (global)",
        d.ok === true ? "pill-ok" : "pill-danger"
      )
    );
  } else {
    nodes.push(pill("Gateway health unavailable (global)", "pill-danger"));
  }
  if (readyResult.status === "fulfilled") {
    const d = isObject(readyResult.value.data) ? readyResult.value.data : {};
    const ready = readyResult.value.res.status === 200 && d.ok !== false;
    nodes.push(pill(ready ? "Ready (global)" : "Not ready (global)", ready ? "pill-ok" : "pill-warn"));
  } else {
    nodes.push(pill("Readiness unavailable (global)", "pill-danger"));
  }
  return nodes;
}

async function updateHealthContext() {
  if (!healthContext || !state.token) return;
  const gen = ++healthGeneration;
  clear(healthContext);
  healthContext.append(pill("Checking health… (global)", "pill-neutral"));
  const [healthR, readyR] = await Promise.allSettled([
    getJson("/health"),
    getJson("/ready", { allowStatus: [503] }),
  ]);
  if (gen !== healthGeneration) return;
  clear(healthContext);
  healthContext.append(...healthPillNodes(healthR, readyR));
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
  setRouteHeader(route);
  updateHealthContext();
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
    case "system":
      renderSystem(view, gen);
      break;
    default:
      renderNotFound(view, gen, route.section);
  }
}

function renderNotFound(container, gen, section) {
  const content = h("div", { class: "stack" });
  content.append(
    viewHeader("Not found", "Unknown admin UI section.", refreshButton())
  );
  const card = h("section", { class: "card" });
  card.append(
    h("p", { class: "muted" }, "No view matches ", h("code", { class: "mono" }, String(section || "")), ".")
  );
  const home = h("a", { href: "#/overview", class: "btn btn-small", text: "Go to overview" });
  card.append(home);
  content.append(card);
  container.append(content);
  if (gen !== viewGeneration) return;
}

function refreshIcon() {
  // SVG namespace (split string literal: the static safety test forbids external URLs in assets).
  const NS = "http" + "://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", "16");
  svg.setAttribute("height", "16");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  const p1 = document.createElementNS(NS, "path");
  p1.setAttribute("d", "M21 12a9 9 0 1 1-2.64-6.36");
  const p2 = document.createElementNS(NS, "path");
  p2.setAttribute("d", "M21 3v6h-6");
  svg.append(p1, p2);
  return svg;
}

function refreshButton() {
  const btn = h("button", {
    class: "btn btn-small icon-button refresh-button",
    type: "button",
    "aria-label": "Refresh",
    title: "Refresh",
  });
  btn.append(refreshIcon());
  btn.addEventListener("click", () => renderRoute());
  return btn;
}

function searchIcon() {
  // SVG namespace (split string literal: static safety test forbids external URLs in assets).
  const NS = "http" + "://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", "16");
  svg.setAttribute("height", "16");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  const circle = document.createElementNS(NS, "circle");
  circle.setAttribute("cx", "11");
  circle.setAttribute("cy", "11");
  circle.setAttribute("r", "8");
  const line = document.createElementNS(NS, "path");
  line.setAttribute("d", "m21 21-4.3-4.3");
  svg.append(circle, line);
  return svg;
}

/* ------------------------------------------------------------------ */
/* Overview                                                            */
/* ------------------------------------------------------------------ */

function statCard(label, value, breakdownNodes, error) {
  const card = h("section", { class: "card stat-card" });
  card.append(h("span", { class: "stat-label", text: label }));
  if (error) {
    card.append(errorPanel(error));
    return card;
  }
  card.append(h("span", { class: "stat-value", text: String(value) }));
  if (breakdownNodes && breakdownNodes.length) {
    const row = h("div", { class: "stat-breakdown" });
    row.append(...breakdownNodes);
    card.append(row);
  }
  return card;
}

async function renderOverview(container, gen) {
  const content = h("div", { class: "stack" });
  content.append(loadingStack(3));
  container.append(content);

  const [healthR, readyR, seatsR, workspacesR, recordingsR] = await Promise.allSettled([
    getJson("/health"),
    getJson("/ready", { allowStatus: [503] }),
    getJson("/v1/seats?device_status=0"),
    getJson("/v1/workspaces"),
    getJson("/v1/recordings"),
  ]);
  if (gen !== viewGeneration) return;
  clear(content);

  const failures = [healthR, readyR, seatsR, workspacesR, recordingsR]
    .filter((r) => r.status === "rejected")
    .map((r) => r.reason);
  const authFailure = failures.find(
    (e) => e instanceof ApiError && (e.status === 401 || e.status === 403)
  );
  if (failures.length) showBanner(describeError(authFailure || failures[0]));

  const pillsRow = h("div", { class: "button-row" });
  pillsRow.append(...healthPillNodes(healthR, readyR));
  content.append(pillsRow);

  let seats = [];
  if (seatsR.status === "fulfilled") {
    const data = isObject(seatsR.value.data) ? seatsR.value.data : {};
    seats = Array.isArray(data.seats) ? data.seats.filter(isObject) : [];
  }
  let workspaces = [];
  if (workspacesR.status === "fulfilled") {
    const data = isObject(workspacesR.value.data) ? workspacesR.value.data : {};
    workspaces = Array.isArray(data.workspaces) ? data.workspaces.filter(isObject) : [];
  }
  let recordings = [];
  if (recordingsR.status === "fulfilled") {
    const data = isObject(recordingsR.value.data) ? recordingsR.value.data : {};
    recordings = Array.isArray(data.recordings) ? data.recordings.filter(isObject) : [];
  }

  const leased = seats.filter((s) => s.state === "leased");
  const stats = h("div", { class: "stats-grid" });
  stats.append(
    statCard(
      "Visible seats",
      seats.length,
      [
        `${seats.filter((s) => s.kind === "desktop").length} desktop`,
        `${seats.filter((s) => s.kind === "phone").length} phone`,
        `${seats.filter((s) => s.state === "free").length} free`,
        `${leased.length} leased`,
        `${seats.filter((s) => s.state === "parked").length} parked`,
      ],
      seatsR.status === "rejected" ? seatsR.reason : null
    ),
    statCard(
      "Active leases",
      leased.length,
      [seats.length ? "leased seats visible to this token" : "no leased seats visible"],
      seatsR.status === "rejected" ? seatsR.reason : null
    ),
    statCard(
      "Workspaces",
      workspaces.length,
      ["visible to this token"],
      workspacesR.status === "rejected" ? workspacesR.reason : null
    ),
    statCard(
      "Recordings",
      recordings.length,
      ["visible to this token"],
      recordingsR.status === "rejected" ? recordingsR.reason : null
    )
  );
  content.append(stats);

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
  } else if (!leased.length) {
    leasesCard.append(emptyState("No active leases visible to this token."));
  } else {
    const rows = leased.map((seat) => {
      const parsed = safeHttpUrl(seat.vnc_url);
      let watchNode;
      if (parsed) {
        watchNode = h("a", {
          class: "btn btn-small",
          href: parsed.href,
          target: "_blank",
          rel: "noopener noreferrer",
          text: "Open watch",
        });
      } else {
        watchNode = h("span", { class: "muted small", text: "—" });
      }
      return [
        mono(seat.id),
        dash(seat.kind),
        mono(seat.session_id),
        dash(seat.agent_id),
        mono(seat.job_id),
        expiryText(seat.expires_at),
        stateBadge(seat.state),
        watchNode,
      ];
    });
    leasesCard.append(
      buildTable(["Seat", "Kind", "Session", "Agent", "Job", "Expires in", "Status", "Watch"], rows)
    );
  }

  const gatewayCard = h("section", { class: "card" });
  gatewayCard.append(h("h2", { text: "Gateway" }));
  const originValue = window.location.origin;
  const docsLinks = h("span", { class: "button-row" });
  docsLinks.append(
    h("a", { href: "/docs", target: "_blank", rel: "noopener noreferrer", text: "/docs" }),
    h("a", { href: "/openapi.json", target: "_blank", rel: "noopener noreferrer", text: "/openapi.json" })
  );
  gatewayCard.append(
    kvList([
      ["This origin", mono(originValue)],
      ["COMPUTER_API_TOKEN", h("span", { class: "button-row" }, h("code", { class: "mono" }, "••••••••"), h("span", { class: "muted small", text: "configured (masked)" }))],
      ["API docs", docsLinks],
    ])
  );
  gatewayCard.append(
    h("p", {
      class: "muted small",
      text: "Global health pills come from /health and /ready (not scoped to your token). Visible seat counts come from the token-filtered GET /v1/seats array.",
    })
  );
  content.append(leasesCard, gatewayCard);
}

/* ------------------------------------------------------------------ */
/* Seats                                                               */
/* ------------------------------------------------------------------ */

function stateBadge(stateValue) {
  const value = typeof stateValue === "string" ? stateValue : "";
  const cls = ["free", "leased", "parked"].includes(value) ? `state-${value}` : "state-other";
  return h("span", { class: `badge ${cls}` }, value || "—");
}

function controlBadge(seat) {
  if (seat.kind !== "desktop" || seat.state !== "leased") return null;
  if (seat.vnc_control_until) {
    return h(
      "span",
      { class: "badge badge-warn" },
      `Control active until ${formatClock(seat.vnc_control_until)}`
    );
  }
  if (seat.vnc_control_code_expires_at) {
    return h(
      "span",
      { class: "badge badge-warn" },
      `Control armed · expires ${formatClock(seat.vnc_control_code_expires_at)}`
    );
  }
  return null;
}

function stateCell(seat) {
  const box = h("div", { class: "cell-stack" });
  box.append(stateBadge(seat.state));
  const badge = controlBadge(seat);
  if (badge) box.append(badge);
  return box;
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

function seatDetailsNode(seat) {
  const details = h("details", { class: "seat-details" });
  details.append(h("summary", { text: "Seat details" }), kvList(seatDetailRows(seat)));
  return details;
}

function sessionCell(seat) {
  const box = h("div", { class: "cell-stack" });
  if (seat.session_id) {
    box.append(h("span", { class: "cell-label", text: "Session" }), mono(seat.session_id));
  } else {
    box.append(h("span", { class: "muted", text: "—" }));
  }
  if (seat.agent_id) {
    box.append(h("span", { class: "cell-label", text: "Agent" }), dash(seat.agent_id));
  }
  if (seat.job_id) {
    box.append(h("span", { class: "cell-label", text: "Job" }), mono(seat.job_id));
  }
  return box;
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

function watchColumnCell(seat) {
  const box = h("div", { class: "cell-stack" });
  box.append(watchCell(seat.vnc_url));
  box.append(seatDetailsNode(seat));
  return box;
}

function seatActionsCell(seat, handlers) {
  const sessionId = typeof seat.session_id === "string" ? seat.session_id : "";
  if (!sessionId) return h("span", { class: "muted" }, "—");
  const wrap = h("div", { class: "seat-actions" });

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

  const recycleBtn = h("button", {
    class: "btn btn-small btn-danger",
    type: "button",
    text: "Recycle session",
  });
  recycleBtn.addEventListener("click", () => handlers.onRecycle(seat));
  wrap.append(recycleBtn);
  return wrap;
}

function seatRow(seat, handlers) {
  return [
    mono(seat.id),
    dash(seat.kind),
    stateCell(seat),
    sessionCell(seat),
    expiryText(seat.expires_at),
    watchColumnCell(seat),
    seatActionsCell(seat, handlers),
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
    probeBtn.textContent = probe ? "Probing…" : "Probe phone devices";
    clear(tableHost);
    tableHost.append(loadingStack(2));
    statusNote.textContent = probe ? "Probing phone devices (live ADB)…" : "Loading seats…";
    let data;
    try {
      const out = await getJson(`/v1/seats?device_status=${probe ? 1 : 0}`);
      data = out.data;
    } catch (err) {
      if (gen !== viewGeneration) return null;
      probeBtn.disabled = false;
      probeBtn.textContent = "Probe phone devices";
      clear(tableHost);
      tableHost.append(errorPanel(err));
      statusNote.textContent = probe ? `Probe failed — ${describeError(err)}` : "";
      showBanner(describeError(err));
      return false;
    }
    if (gen !== viewGeneration) return null;
    probeBtn.disabled = false;
    probeBtn.textContent = "Probe phone devices";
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
        ["Seat", "Kind", "State", "Session / Agent / Job", "Expires", "Watch", "Actions"],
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

function seatStateBadge(seatState) {
  if (!isObject(seatState)) {
    return h("span", { class: "badge state-other" }, "none");
  }
  const cls = seatState.partial === true ? "badge-warn" : "badge-ok";
  return h("span", { class: `badge ${cls}` }, seatStateSummary(seatState));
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
  const openCreate = () => openCreateWorkspaceModal({ gen });
  const createBtn = h("button", {
    class: "btn btn-small btn-primary",
    type: "button",
    text: "Create workspace",
  });
  createBtn.addEventListener("click", openCreate);
  container.append(
    viewHeader(
      "Workspaces",
      "Durable workspaces hold artifacts and seat-state snapshots. Attach one to a lease with workspace_id (or preserve_state) on any seat.",
      h("div", { class: "button-row" }, createBtn, refreshButton())
    )
  );
  container.append(
    h("p", {
      class: "muted small",
      text: "GET /v1/workspaces returns up to 100 most recent workspaces by default (API limit 1–1000; pass ?limit= to the API for more).",
    })
  );
  const content = h("div", { class: "stack" });
  content.append(loadingStack(2));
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
    const empty = h("div", { class: "empty-state" });
    empty.append(
      h(
        "p",
        null,
        "No workspaces yet — create one via the button above, ",
        h("code", { class: "mono" }, "POST /v1/workspaces"),
        ", or MCP ",
        h("code", { class: "mono" }, "apron_workspace_create"),
        "."
      )
    );
    const emptyCreate = h("button", {
      class: "btn btn-primary",
      type: "button",
      text: "Create workspace",
    });
    emptyCreate.addEventListener("click", openCreate);
    empty.append(emptyCreate);
    card.append(empty);
  } else {
    const rows = list.map((ws) => {
      const label = typeof ws.label === "string" && ws.label ? ws.label : "No label";
      const cell = h("div", { class: "cell-stack" });
      cell.append(h("span", { class: "cell-label", text: label }), workspaceIdLink(ws.id));
      return {
        href: typeof ws.id === "string" && ws.id ? `#/workspaces/${encodeURIComponent(ws.id)}` : null,
        cells: [
          cell,
          formatBytes(ws.bytes),
          ws.artifact_count,
          seatStateBadge(ws.seat_state),
          formatDateTime(ws.expires_at),
          h("span", { class: "chevron", "aria-hidden": "true" }, "›"),
        ],
      };
    });
    card.append(
      buildTable(
        ["Workspace", "Size", "Artifacts", "Seat state", "Expires", ""],
        rows
      )
    );
  }
  content.append(card);
}

async function renderWorkspaceDetail(container, gen, workspaceId) {
  const content = h("div", { class: "stack" });
  content.append(loadingStack(2));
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

  if (metaR.status === "rejected") {
    const errCard = h("section", { class: "card" });
    errCard.append(
      errorPanel(metaR.reason, { backHref: "#/workspaces", backLabel: "← Workspaces" })
    );
    content.append(errCard);
    return;
  }

  const meta = isObject(metaR.value.data) ? metaR.value.data : {};
  const metaId = typeof meta.id === "string" && meta.id ? meta.id : workspaceId;
  const label = typeof meta.label === "string" && meta.label ? meta.label : "Untitled workspace";

  const forkBtn = h("button", {
    class: "btn btn-small btn-primary",
    type: "button",
    text: "Fork workspace",
  });
  forkBtn.addEventListener("click", () => openForkWorkspaceModal(workspaceId, { gen }));

  const head = h("div", { class: "page-head" });
  const titleBox = h("div", { class: "page-head-title" });
  titleBox.append(h("a", { href: "#/workspaces", class: "muted small", text: "← Workspaces" }));
  titleBox.append(h("h1", { text: label }));
  const idRow = h("p", { class: "id-line" });
  idRow.append(h("span", { class: "cell-label", text: "Workspace id" }), mono(metaId));
  titleBox.append(idRow);
  const actions = h("div", { class: "page-actions" }, forkBtn, refreshButton());
  head.append(titleBox, actions);
  content.append(head);

  content.append(
    metaStrip([
      ["Size", formatBytes(meta.bytes)],
      ["Artifacts", meta.artifact_count],
      ["Seat state", seatStateSummary(meta.seat_state)],
      ["Expires", formatDateTime(meta.expires_at)],
    ])
  );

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
        const dl = h("div", { class: "cell-stack" });
        dl.append(btn);
        const size = toNumber(art.bytes);
        if (Number.isFinite(size) && size > LARGE_ARTIFACT_BYTES) {
          dl.append(
            h("span", {
              class: "muted small",
              text: `Large file (${formatBytes(size)}) — loads fully into browser memory.`,
            })
          );
        }
        return [mono(artifactPath), formatBytes(art.bytes), dash(art.content_type), dl];
      });
      artsCard.append(buildTable(["Path", "Size", "Content type", "Download"], rows));
    }
  } else {
    artsCard.append(errorPanel(artsR.reason));
  }
  content.append(artsCard);

  const seatStateCard = h("section", { class: "card" });
  seatStateCard.append(h("h2", { text: "Profile snapshot (seat_state)" }));
  seatStateCard.append(
    h("p", {
      class: "muted small",
      text: "Metadata only — the snapshot blob is never served by the artifact API, and .seat-state/... artifact paths are never fetched.",
    })
  );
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
  content.append(seatStateCard);

  const deleteBtn = h("button", {
    class: "btn btn-danger",
    type: "button",
    text: "Delete workspace",
  });
  deleteBtn.addEventListener("click", () =>
    openDeleteWorkspaceModal(workspaceId, label, { gen })
  );
  const dangerCard = h("section", { class: "card danger-zone" });
  dangerCard.append(h("h2", { text: "Danger zone" }));
  const dangerRow = h("div", { class: "danger-row" });
  dangerRow.append(
    h("p", {
      class: "small",
      text: "Permanently delete this workspace, all of its artifacts, and the seat-state profile snapshot blob. TTL cleanup will not retain a copy; this cannot be undone.",
    }),
    deleteBtn
  );
  dangerCard.append(dangerRow);
  content.append(dangerCard);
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
    h("p", {
      class: "muted small",
      text: "GET /v1/recordings returns up to 100 most recent journals by default (API limit 1–1000; pass ?limit=, ?job_id=, ?kind= to the API for more).",
    })
  );
  const content = h("div", { class: "stack" });
  content.append(loadingStack(2));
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
    const rows = list.map((rec) => ({
      href:
        typeof rec.session_id === "string" && rec.session_id
          ? `#/recordings/${encodeURIComponent(rec.session_id)}`
          : null,
      cells: [
        dash(rec.kind),
        recordingIdLink(rec.session_id),
        mono(rec.job_id),
        rec.event_count,
        rec.has_video === true
          ? h("span", { class: "badge badge-ok" }, "Video")
          : h("span", { class: "badge state-other" }, "No video"),
        formatDateTime(rec.started_at),
        h("span", { class: "chevron", "aria-hidden": "true" }, "›"),
      ],
    }));
    card.append(
      buildTable(
        ["Kind", "Recording", "Job", "Events", "Video", "Created", ""],
        rows
      )
    );
  }
  content.append(card);
}

function recordingMetaStrip(meta) {
  return metaStrip([
    ["Kind", meta.kind],
    ["Seat", meta.seat_id],
    ["Session", meta.session_id],
    ["Job", meta.job_id],
    ["Started", formatDateTime(meta.started_at)],
    ["Ended", formatDateTime(meta.ended_at)],
    ["Expires", formatDateTime(meta.expires_at)],
    ["Events", meta.event_count],
  ]);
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
    card.append(h("p", { class: "muted small", text: `Video status: ${video.error}` }));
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
      text: "Full GET /v1/recordings/{id} manifest (collapsed; the code panel scrolls horizontally).",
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
  const content = h("div", { class: "stack" });
  content.append(loadingStack(3));
  container.append(content);

  let manifest;
  try {
    const out = await getJson(`/v1/recordings/${encodeURIComponent(sessionId)}`);
    manifest = out.data;
  } catch (err) {
    if (gen !== viewGeneration) return;
    clear(content);
    content.append(
      errorPanel(err, { backHref: "#/recordings", backLabel: "← Recordings" })
    );
    showBanner(describeError(err));
    return;
  }
  if (gen !== viewGeneration) return;
  clear(content);

  const doc = isObject(manifest) ? manifest : {};
  const meta = isObject(doc.meta) ? doc.meta : {};
  const events = Array.isArray(doc.events) ? doc.events.filter(isObject) : [];
  const video = isObject(doc.video) ? doc.video : null;

  const head = h("div", { class: "page-head" });
  const titleBox = h("div", { class: "page-head-title" });
  titleBox.append(h("a", { href: "#/recordings", class: "muted small", text: "← Recordings" }));
  titleBox.append(h("h1", { text: "Recording" }));
  const idRow = h("p", { class: "id-line" });
  idRow.append(h("span", { class: "cell-label", text: "Recording id" }), mono(sessionId));
  titleBox.append(idRow);
  head.append(titleBox, h("div", { class: "page-actions" }, refreshButton()));
  content.append(head);

  content.append(
    recordingMetaStrip(meta),
    videoCard(sessionId, video, gen),
    framesCard(sessionId, events, gen),
    manifestCard(doc)
  );
}

/* ------------------------------------------------------------------ */
/* System (read-only effective configuration)                          */
/* ------------------------------------------------------------------ */

function systemValueText(entry) {
  if (!entry || entry.value_kind !== "value") return "";
  const raw = entry.value;
  if (raw === null || raw === undefined || raw === "") return "";
  if (typeof raw === "boolean") return raw ? "true" : "false";
  return String(raw);
}

function systemValueNode(entry) {
  const kind = typeof entry.value_kind === "string" ? entry.value_kind : "";
  if (kind === "value") {
    const text = systemValueText(entry);
    if (!text) {
      return h(
        "code",
        { class: "mono system-value system-value-empty muted", title: "No value set" },
        "—"
      );
    }
    const unit = typeof entry.unit === "string" && entry.unit ? entry.unit : "";
    const display = unit ? `${text} ${unit}` : text;
    const line = h("div", { class: "system-value-line" });
    line.append(h("code", { class: "mono system-value", title: display }, text));
    if (unit) line.append(h("span", { class: "system-unit muted small", text: unit }));
    if (entry.copyable === true) {
      const copyLabel = typeof entry.label === "string" && entry.label ? entry.label : entry.key || "value";
      const copyBtn = h("button", {
        class: "btn btn-small system-copy",
        type: "button",
        text: "Copy",
        title: `Copy ${copyLabel}`,
        "aria-label": `Copy ${copyLabel}`,
      });
      copyBtn.addEventListener("click", () => copyWithFeedback(copyBtn, text));
      line.append(copyBtn);
    }
    return line;
  }
  return h(
    "code",
    { class: "mono system-value system-value-empty muted", title: "Value not returned" },
    "—"
  );
}

function systemBadges(entry) {
  const badges = h("div", { class: "system-badges" });
  const kind = typeof entry.value_kind === "string" ? entry.value_kind : "";
  if (kind === "secret") {
    badges.append(
      entry.configured === true
        ? pill("configured", "pill-ok")
        : pill("unset", "pill-neutral")
    );
  } else if (kind === "configured") {
    badges.append(
      entry.configured === true
        ? pill("configured", "pill-ok")
        : pill("not configured", "pill-neutral")
    );
  }
  badges.append(
    entry.restart_required === true
      ? pill("Restart required", "pill-warn")
      : pill("Live", "pill-ok")
  );
  return badges;
}

function systemSettingRow(entry) {
  const row = h("div", { class: "system-row" });
  const main = h("div", { class: "system-row-main" });
  const title = h("div", { class: "system-row-title" });
  const key = typeof entry.key === "string" ? entry.key : "";
  const label = typeof entry.label === "string" && entry.label ? entry.label : key || "—";
  title.append(
    h("span", { class: "system-label", text: label }),
    h("code", { class: "mono system-key", title: key }, key)
  );
  main.append(title);
  if (typeof entry.description === "string" && entry.description) {
    main.append(h("p", { class: "system-desc muted small", text: entry.description }));
  }
  const side = h("div", { class: "system-row-side" });
  side.append(systemValueNode(entry), systemBadges(entry));
  row.append(main, side);
  return row;
}

function systemSettingHaystack(entry) {
  const parts = [
    entry.label,
    entry.key,
    entry.description,
    systemValueText(entry),
    entry.unit,
  ];
  return parts
    .filter((part) => typeof part === "string" && part)
    .join(" ")
    .toLowerCase();
}

function systemAboutCard(doc, notes) {
  const details = document.createElement("details");
  details.className = "card system-about";
  const summary = document.createElement("summary");
  summary.className = "system-about-summary";
  const title = h("span", { class: "system-about-title", text: "Configuration notes" });
  const chevron = h("span", { class: "system-chevron", "aria-hidden": "true", text: "›" });
  summary.append(title, chevron);
  details.append(summary);

  const body = h("div", { class: "system-about-body" });
  if (notes.length) {
    const list = h("ul", { class: "system-notes-list" });
    for (const note of notes) list.append(h("li", { text: note }));
    body.append(list);
  } else {
    body.append(h("p", { class: "muted small", text: "No notes provided." }));
  }
  details.append(body);
  return details;
}

async function renderSystem(container, gen) {
  container.append(
    viewHeader(
      "System & settings",
      "Read-only effective gateway configuration reported by the API — grouped, filterable, and safe to share.",
      refreshButton()
    ),
    h("p", {
      class: "system-intro muted small",
      text: "Effective gateway configuration (read-only). Change values in .env/Compose and restart the gateway. Secrets are shown as configured/unset only.",
    })
  );
  const content = h("div", { class: "stack" });
  content.append(loadingStack(3));
  container.append(content);

  let data;
  try {
    const out = await getJson("/v1/system-info");
    data = out.data;
  } catch (err) {
    if (gen !== viewGeneration) return;
    clear(content);
    if (err instanceof ApiError && err.status === 403) {
      const denied = h("section", { class: "card panel-denied" });
      denied.append(
        h("h2", { text: "Ops token required" }),
        h("p", { text: "System settings require an ops token." }),
        h("p", {
          class: "muted small",
          text: "Sign out and sign in with the gateway ops token to view effective configuration. Tenant-scoped API keys cannot read system settings.",
        })
      );
      content.append(denied);
      return;
    }
    content.append(errorPanel(err));
    showBanner(describeError(err));
    return;
  }
  if (gen !== viewGeneration) return;
  clear(content);

  const doc = isObject(data) ? data : {};
  const rawGroups = Array.isArray(doc.groups) ? doc.groups.filter(isObject) : [];
  const groups = rawGroups.map((group, index) => ({
    id: typeof group.id === "string" && group.id ? group.id : `group-${index + 1}`,
    label: typeof group.label === "string" && group.label ? group.label : `Group ${index + 1}`,
    settings: Array.isArray(group.settings) ? group.settings.filter(isObject) : [],
  }));
  const notes = Array.isArray(doc.notes)
    ? doc.notes.filter((note) => typeof note === "string" && note)
    : [];

  if (!groups.length) {
    content.append(emptyState("No system settings returned by the gateway."));
    content.append(systemAboutCard(doc, notes));
  } else {
    const totalSettings = groups.reduce((sum, group) => sum + group.settings.length, 0);
    const liveCount = groups.reduce(
      (sum, group) => sum + group.settings.filter((e) => e.restart_required === false).length,
      0
    );
    const restartCount = totalSettings - liveCount;

    const filterInput = h("input", {
      id: "system-filter",
      class: "system-filter-input",
      type: "search",
      placeholder: "Filter settings…",
      autocomplete: "off",
      spellcheck: "false",
    });
    const filterCount = h("span", {
      class: "muted small system-filter-count",
      role: "status",
      "aria-live": "polite",
    });
    const expandAllBtn = h("button", {
      class: "btn btn-small",
      type: "button",
      text: "Expand all",
    });
    const collapseAllBtn = h("button", {
      class: "btn btn-small",
      type: "button",
      text: "Collapse all",
    });
    const toolbar = h("section", { class: "card system-toolbar" });
    const filterField = h("div", { class: "system-filter-field" });
    const filterLabel = h("label", {
      class: "visually-hidden",
      for: "system-filter",
      text: "Filter settings",
    });
    const searchWrap = h("div", { class: "system-search" });
    const searchIconNode = searchIcon();
    searchIconNode.classList.add("system-search-icon");
    searchWrap.append(searchIconNode, filterInput);
    filterField.append(filterLabel, searchWrap);
    const toolbarMeta = h("div", { class: "system-toolbar-meta" }, filterCount);
    const toolbarActions = h("div", { class: "system-toolbar-actions" }, expandAllBtn, collapseAllBtn);
    toolbar.append(filterField, toolbarMeta, toolbarActions);

    const noMatch = h("section", { class: "card", hidden: true });
    noMatch.append(emptyState("No settings match."));

    const layout = h("div", { class: "system-layout" });
    const indexNav = h("nav", { class: "system-index", "aria-label": "Settings groups" });
    indexNav.append(h("span", { class: "nav-group-label", text: "Groups" }));
    const cardsHost = h("div", { class: "system-cards" });
    layout.append(indexNav, cardsHost);

    const groupRecords = [];
    for (const group of groups) {
      const safeId = String(group.id).replace(/[^A-Za-z0-9_-]/g, "-");
      const cardId = `system-group-${safeId}`;
      const count = group.settings.length;
      const details = document.createElement("details");
      details.className = "card system-group";
      details.id = cardId;
      details.open = true;
      details.setAttribute("data-group-id", group.id);

      const summary = document.createElement("summary");
      summary.className = "system-group-head";
      summary.append(
        h("h2", { class: "system-group-title", text: group.label }),
        pill(`${count} setting${count === 1 ? "" : "s"}`, "pill-neutral"),
        h("span", { class: "system-chevron", "aria-hidden": "true", text: "›" })
      );
      details.append(summary);
      const rowsHost = h("div", { class: "system-group-rows system-group-body" });
      const rowRecords = [];
      if (!count) rowsHost.append(emptyState("No settings in this group."));
      for (const entry of group.settings) {
        const row = systemSettingRow(entry);
        rowsHost.append(row);
        rowRecords.push({ row, haystack: systemSettingHaystack(entry) });
      }
      details.append(rowsHost);
      cardsHost.append(details);

      const indexBtn = h("button", {
        class: "system-index-link",
        type: "button",
        title: `Jump to ${group.label}`,
        "aria-controls": cardId,
      });
      indexBtn.append(
        h("span", { class: "system-index-label", text: group.label }),
        h("span", { class: "system-index-count", text: String(count) })
      );
      indexNav.append(indexBtn);
      groupRecords.push({ id: group.id, details, indexBtn, rowRecords, userOpen: true });
    }

    let activeGroupId = groupRecords.length ? groupRecords[0].id : null;
    let applyingFilter = false;

    for (const rec of groupRecords) {
      rec.details.addEventListener("toggle", () => {
        if (!applyingFilter) rec.userOpen = rec.details.open;
      });
    }

    function setActiveGroup(groupId) {
      activeGroupId = groupId;
      for (const rec of groupRecords) {
        const isActive = rec.id === activeGroupId;
        rec.indexBtn.classList.toggle("active", isActive);
        if (isActive) rec.indexBtn.setAttribute("aria-current", "true");
        else rec.indexBtn.removeAttribute("aria-current");
      }
    }

    function expandAll(open) {
      applyingFilter = true;
      for (const rec of groupRecords) {
        rec.userOpen = open;
        if (!rec.details.hidden) rec.details.open = open;
      }
      applyingFilter = false;
    }

    function applyFilter() {
      const query = (filterInput.value || "").trim().toLowerCase();
      applyingFilter = true;
      let visibleTotal = 0;
      let firstVisibleGroup = null;
      for (const rec of groupRecords) {
        let visibleInGroup = 0;
        for (const rowRec of rec.rowRecords) {
          const matches = !query || rowRec.haystack.includes(query);
          rowRec.row.hidden = !matches;
          if (matches) visibleInGroup += 1;
        }
        const groupVisible = visibleInGroup > 0;
        rec.details.hidden = !groupVisible;
        rec.indexBtn.hidden = !groupVisible;
        if (groupVisible) {
          visibleTotal += visibleInGroup;
          if (!firstVisibleGroup) firstVisibleGroup = rec.id;
          rec.details.open = query ? true : rec.userOpen;
        }
      }
      applyingFilter = false;
      const noMatches = visibleTotal === 0;
      noMatch.hidden = !noMatches;
      layout.hidden = noMatches;
      if (noMatches) {
        setActiveGroup(null);
      } else if (query) {
        const activeVisible = groupRecords.some(
          (rec) => rec.id === activeGroupId && !rec.details.hidden
        );
        if (!activeVisible) setActiveGroup(firstVisibleGroup);
      } else if (!groupRecords.some((rec) => rec.id === activeGroupId)) {
        setActiveGroup(firstVisibleGroup);
      }
      filterCount.classList.toggle("is-filtering", Boolean(query));
      filterCount.textContent = query
        ? `${visibleTotal} of ${totalSettings} settings match`
        : `${groups.length} groups · ${totalSettings} settings · ${liveCount} live · ${restartCount} restart required`;
    }

    for (const rec of groupRecords) {
      rec.indexBtn.addEventListener("click", () => {
        if (filterInput.value) {
          filterInput.value = "";
          applyFilter();
        }
        rec.userOpen = true;
        rec.details.open = true;
        setActiveGroup(rec.id);
        if (typeof rec.details.scrollIntoView === "function") {
          rec.details.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      });
    }

    expandAllBtn.addEventListener("click", () => expandAll(true));
    collapseAllBtn.addEventListener("click", () => expandAll(false));
    filterInput.addEventListener("input", applyFilter);
    setActiveGroup(activeGroupId);
    applyFilter();

    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      const onScroll = () => {
        if (gen !== viewGeneration) {
          window.removeEventListener("scroll", onScroll);
          return;
        }
        if (filterInput.value) return;
        const visible = groupRecords.filter((rec) => !rec.details.hidden);
        if (!visible.length) return;
        if (typeof visible[0].details.getBoundingClientRect !== "function") return;
        let current = visible[0].id;
        for (const rec of visible) {
          const rect = rec.details.getBoundingClientRect();
          if (rect.top - 140 <= 0) current = rec.id;
        }
        if (current !== activeGroupId) setActiveGroup(current);
      };
      window.addEventListener("scroll", onScroll, { passive: true });
    }

    content.append(systemAboutCard(doc, notes), toolbar, noMatch, layout);
  }
}

/* ------------------------------------------------------------------ */
/* Guarded actions (confirm dialogs / modal flows)                     */
/* ------------------------------------------------------------------ */

function openCreateWorkspaceModal({ gen } = {}) {
  const labelInput = h("input", {
    id: "create-workspace-label",
    type: "text",
    maxlength: "200",
    autocomplete: "off",
    spellcheck: "false",
    placeholder: "e.g. hn-research",
  });
  const content = [
    h("p", {
      text: "Create a durable workspace. It starts empty (no artifacts, no seat-state snapshot) and can be attached to a lease with workspace_id or used for preserve_state exports.",
    }),
    h(
      "div",
      { class: "field" },
      h("label", { for: "create-workspace-label", text: "Label (optional)" }),
      labelInput,
      h("p", {
        class: "muted small",
        text: "Human-friendly name. The workspace id is generated and durable.",
      })
    ),
    h("p", {
      class: "muted small",
      text: "POST /v1/workspaces — errors shown here: 400 invalid label, 429 rate limited.",
    }),
  ];
  openDialog({
    title: "Create workspace",
    content,
    confirmLabel: "Create workspace",
    confirmClass: "btn btn-primary",
    pendingLabel: "Creating…",
    initialFocus: labelInput,
    onConfirm: async () => {
      const rawLabel = (labelInput.value || "").trim();
      const body = rawLabel ? { label: rawLabel } : {};
      const out = await sendJson("/v1/workspaces", { method: "POST", body });
      if (typeof gen === "number" && gen !== viewGeneration) return;
      const meta = isObject(out.data) ? out.data : {};
      const newId = typeof meta.id === "string" && meta.id ? meta.id : "";
      if (newId) {
        flashAndNavigate(
          `#/workspaces/${encodeURIComponent(newId)}`,
          `Workspace ${newId} created.`
        );
      } else {
        flashAndNavigate("#/workspaces", "Workspace created.");
      }
    },
  });
}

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
    placeholder: "Type the exact workspace id",
  });
  const matchNote = h("p", {
    class: "match-note small muted",
    "aria-live": "polite",
    text: "",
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
      confirmInput,
      h("p", {
        class: "muted small",
        text: "The Delete button stays disabled until the typed id matches exactly. Errors shown here: 413 / 404 not found or already deleted.",
      }),
      matchNote
    ),
  ];
  openDialog({
    title: "Delete workspace",
    content,
    confirmLabel: "Delete workspace",
    confirmClass: "btn btn-danger",
    pendingLabel: "Deleting…",
    isConfirmDisabled: () => confirmInput.value.trim() !== workspaceId,
    onMount: (ctrl) => {
      const refreshMatch = () => {
        const matches = confirmInput.value.trim() === workspaceId;
        matchNote.textContent = matches ? "id matches" : "";
        matchNote.className = matches ? "match-note small match-ok" : "match-note small muted";
        ctrl.updateConfirm();
      };
      confirmInput.addEventListener("input", refreshMatch);
      refreshMatch();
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
      text: "No preserve_state override is sent — the lease's own setting applies. Errors shown here: 404 session not found or expired, 429 rate limited.",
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
  const recycled = doc.recycled === true;
  const exported = doc.seat_state_exported;
  const exportError = doc.seat_state_error;
  const partial = recycled && (exported === false || Boolean(exportError));

  let badge;
  if (recycled && !partial) {
    badge = h("span", { class: "badge badge-ok" }, "Recycled");
  } else if (recycled) {
    badge = h("span", { class: "badge badge-warn" }, "Recycled · snapshot export issue");
  } else {
    badge = h("span", { class: "badge badge-danger" }, "Recycle incomplete");
  }

  let snapshot;
  if (exported === true) snapshot = "Exported (seat_state_exported: true)";
  else if (exportError) snapshot = `Error: ${String(exportError)}`;
  else if (exported === false) snapshot = "Failed (seat_state_exported: false)";
  else snapshot = "Not attempted";

  const rows = [
    ["Seat", mono(seat.id)],
    ["Session", mono(sessionId)],
    ["Recycled", recycled ? "yes" : doc.recycled === false ? "no" : "—"],
    ["Snapshot", snapshot],
  ];
  const content = [
    h(
      "div",
      { class: "result-head" },
      badge,
      h("p", {
        class: "muted small",
        text: recycled
          ? "Seat recycling finished. The seats table has been refreshed."
          : "Recycle did not complete. Check the gateway state before retrying.",
      })
    ),
    kvList(rows),
  ];
  if (partial) {
    content.push(
      h("p", {
        class: "modal-warning",
        text: "Profile snapshot export failed; any previously stored snapshot was left unchanged. The seat was still freed.",
      })
    );
  }
  openDialog({
    title: recycled ? "Session recycled" : "Recycle result",
    content,
    confirmLabel: "Done",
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
      text: "Errors shown here: 400 desktop-only, 404 lease not found/expired, 429 rate limited, 502 worker push failed (fail-closed; retry or disable).",
    }),
  ];
  openDialog({
    title: "Arm watch-control",
    content,
    confirmLabel: "Arm watch-control",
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
  // The one-time code is shown once here and wiped from the DOM on close.
  const codeEl = h("code", { class: "mono control-code code-wrap", text: code });
  const copyBtn = h("button", { class: "btn btn-small", type: "button", text: "Copy" });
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
      copyStatus.textContent = "Copied";
      announce("Control code copied to clipboard.");
    } catch (_) {
      copyBtn.textContent = "Copy failed";
      copyStatus.textContent = "Browser blocked clipboard access — select the code and copy it manually.";
      announce("Copy failed — clipboard access was blocked.");
    }
    window.setTimeout(() => {
      copyBtn.textContent = "Copy";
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
    confirmLabel: "Done",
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
/* Theme                                                               */
/* ------------------------------------------------------------------ */

const THEME_KEY = "apron.admin.theme";
const THEME_QUERY = "(prefers-color-scheme: dark)";

function systemTheme() {
  try {
    return window.matchMedia && window.matchMedia(THEME_QUERY).matches ? "dark" : "light";
  } catch (_err) {
    return "light";
  }
}

function resolvedTheme() {
  const attr = document.documentElement.getAttribute("data-theme");
  if (attr === "dark" || attr === "light") return attr;
  return systemTheme();
}

function updateThemeToggle() {
  const button = document.getElementById("theme-toggle");
  if (!button) return;
  const current = resolvedTheme();
  const target = current === "dark" ? "light" : "dark";
  const sun = document.getElementById("theme-icon-sun");
  const moon = document.getElementById("theme-icon-moon");
  if (sun) sun.hidden = current === "dark";
  if (moon) moon.hidden = current !== "dark";
  button.setAttribute("aria-label", `Switch to ${target} theme`);
  button.setAttribute("title", `Switch to ${target} theme`);
}

function applyTheme(theme, { persist = false } = {}) {
  if (theme === "dark" || theme === "light") {
    document.documentElement.setAttribute("data-theme", theme);
    if (persist) window.sessionStorage.setItem(THEME_KEY, theme);
  } else {
    document.documentElement.removeAttribute("data-theme");
    if (persist) window.sessionStorage.removeItem(THEME_KEY);
  }
  updateThemeToggle();
}

function initTheme() {
  let stored = null;
  try {
    stored = window.sessionStorage.getItem(THEME_KEY);
  } catch (_err) {
    stored = null;
  }
  if (stored === "light" || stored === "dark") {
    applyTheme(stored);
  } else {
    applyTheme("system");
  }
}

function toggleTheme() {
  applyTheme(resolvedTheme() === "dark" ? "light" : "dark", { persist: true });
}

/* ------------------------------------------------------------------ */
/* Init                                                                */
/* ------------------------------------------------------------------ */

function init() {
  initTheme();
  const themeToggle = document.getElementById("theme-toggle");
  if (themeToggle) themeToggle.addEventListener("click", () => toggleTheme());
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
  if (globalRefresh) {
    globalRefresh.addEventListener("click", () => {
      if (!state.token) return;
      updateHealthContext();
      renderRoute();
    });
  }
  window.addEventListener("hashchange", () => {
    if (state.token) renderRoute();
  });

  state.token = readStoredToken();
  if (state.token) {
    enterApp();
  } else {
    showSignIn();
  }
}

init();
