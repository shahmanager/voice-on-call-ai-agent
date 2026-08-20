/* Agent Workbench — the live dashboard + toolkit form for the On-Call agent.
 *
 * Shares the Vantage session token (sessionStorage) with the other screens, so a login on any
 * desk carries here. Reads /api/v1/oncall/dashboard (the workbench snapshot) and /toolkit (the
 * client-configurable action set), and writes through /api/v1/oncall/action. Confirming an action
 * here supplies the approval a side-effect action requires — the same gate the agent obeys on a
 * call (there the caller's spoken "yes" is the approval).
 */

const TOKEN_KEY = "vantage.renew.token";
const state = {
  token: sessionStorage.getItem(TOKEN_KEY) || "",
  user: null,
  toolkit: [],
  timer: null,
};

async function api(path, payload) {
  const options = {
    method: payload === undefined ? "GET" : "POST",
    headers: { "Content-Type": "application/json" },
  };
  if (state.token) options.headers.Authorization = `Bearer ${state.token}`;
  if (payload !== undefined) options.body = JSON.stringify(payload);

  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error(`Cannot reach the server at ${location.origin}. Is it running?`);
  }
  const body = await response.json().catch(() => ({}));
  const serverMessage = body?.error?.message;

  if (response.status === 401) {
    if (path === "/api/v1/auth/login") throw new Error(serverMessage || "Invalid username or password.");
    signOut();
    throw new Error(serverMessage || "Session expired. Sign in again.");
  }
  if (response.status === 403) throw new Error(serverMessage || "Not permitted (needs confirmation or a writer role).");
  if (response.status === 404 && body?.error?.code === "MODULE_DISABLED") {
    throw new Error("The On-Call module is not enabled on this deployment.");
  }
  if (!response.ok) throw new Error(serverMessage || `Request failed (${response.status}).`);
  return body.data;
}

/* ------------------------------------------------------------------ auth */

const el = (id) => document.getElementById(id);

async function signIn(username, password) {
  const data = await api("/api/v1/auth/login", { username, password });
  state.token = data.token;
  state.user = data;
  sessionStorage.setItem(TOKEN_KEY, data.token);
}

function signOut() {
  state.token = "";
  state.user = null;
  if (state.timer) clearInterval(state.timer);
  sessionStorage.removeItem(TOKEN_KEY);
  el("desk").hidden = true;
  el("login").hidden = false;
}

/* ------------------------------------------------------------------ toolkit form */

function fieldControl(field) {
  const wrap = document.createElement("label");
  wrap.textContent = field.label + (field.required ? " *" : "");
  let input;
  if (field.type === "choice" && (field.choices || []).length) {
    input = document.createElement("select");
    for (const choice of field.choices) {
      const opt = document.createElement("option");
      opt.value = choice;
      opt.textContent = choice;
      input.appendChild(opt);
    }
  } else {
    input = document.createElement("input");
    input.type = field.type === "number" ? "number" : "text";
  }
  input.dataset.field = field.name;
  input.dataset.ftype = field.type;
  wrap.appendChild(input);
  return wrap;
}

function renderActionForm() {
  const action = state.toolkit.find((a) => a.key === el("action-select").value);
  el("action-desc").textContent = action ? action.description : "";
  const host = el("action-fields");
  host.innerHTML = "";
  if (!action) return;
  for (const field of action.fields) host.appendChild(fieldControl(field));
}

function populateToolkit() {
  const select = el("action-select");
  select.innerHTML = "";
  for (const action of state.toolkit) {
    const opt = document.createElement("option");
    opt.value = action.key;
    opt.textContent = action.label + (action.side_effect ? "  ·  needs confirmation" : "");
    select.appendChild(opt);
  }
  renderActionForm();
}

async function submitAction() {
  const key = el("action-select").value;
  const payload = {};
  for (const input of el("action-fields").querySelectorAll("[data-field]")) {
    const value = input.value.trim();
    if (value === "") continue;
    payload[input.dataset.field] = input.dataset.ftype === "number" ? Number(value) : value;
  }
  const result = el("action-result");
  result.hidden = false;
  result.className = "result";
  result.textContent = "Logging…";
  try {
    // The authenticated dispatcher confirming here is the approval a side-effect action needs.
    const out = await api("/api/v1/oncall/action", {
      action: key,
      payload,
      call_id: el("action-call-id").value.trim(),
      approval_id: Date.now(),
    });
    result.classList.add("ok");
    result.textContent = `Logged: ${out.action || key}` +
      (out.duplicate ? " (already recorded)" : "") +
      (out.order_id ? ` · order #${out.order_id}` : "") +
      (out.action_id ? ` · action #${out.action_id}` : "") +
      (out.record_id ? ` · record #${out.record_id}` : "");
    for (const input of el("action-fields").querySelectorAll("[data-field]")) input.value = "";
    await refresh();
  } catch (err) {
    result.classList.add("bad");
    result.textContent = err.message;
  }
}

/* ------------------------------------------------------------------ live dashboard */

function timeAgo(iso) {
  if (!iso) return "";
  const then = Date.parse(iso.replace(" ", "T") + (iso.endsWith("Z") ? "" : "Z"));
  if (Number.isNaN(then)) return iso;
  const secs = Math.max(0, Math.round((Date.now() - then) / 1000));
  if (secs < 60) return `${secs}s ago`;
  if (secs < 3600) return `${Math.round(secs / 60)}m ago`;
  return `${Math.round(secs / 3600)}h ago`;
}

function row(title, subtitle, when) {
  const div = document.createElement("div");
  div.className = "row";
  div.innerHTML =
    `<div class="row-main"><span class="row-title"></span><span class="row-sub"></span></div>` +
    `<span class="row-when"></span>`;
  div.querySelector(".row-title").textContent = title;
  div.querySelector(".row-sub").textContent = subtitle || "";
  div.querySelector(".row-when").textContent = when || "";
  return div;
}

function fill(hostId, items, toRow, empty) {
  const host = el(hostId);
  host.innerHTML = "";
  if (!items || !items.length) {
    const p = document.createElement("p");
    p.className = "muted empty";
    p.textContent = empty;
    host.appendChild(p);
    return;
  }
  for (const item of items) host.appendChild(toRow(item));
}

async function refresh() {
  const data = await api("/api/v1/oncall/dashboard");
  const counts = data.counts || {};
  el("counts").innerHTML = "";
  for (const [label, key] of [["Orders", "orders"], ["Tickets", "tickets"],
       ["Escalations", "escalations"], ["Records", "records"]]) {
    const card = document.createElement("div");
    card.className = "count";
    card.innerHTML = `<span class="count-n"></span><span class="count-l"></span>`;
    card.querySelector(".count-n").textContent = counts[key] ?? 0;
    card.querySelector(".count-l").textContent = label;
    el("counts").appendChild(card);
  }
  el("tag-orders").textContent = counts.orders ?? 0;
  el("tag-tickets").textContent = counts.tickets ?? 0;
  el("tag-escalations").textContent = counts.escalations ?? 0;
  el("tag-records").textContent = counts.records ?? 0;

  const actions = data.actions || [];
  fill("orders", data.orders, (o) =>
    row(o.product, [o.quantity && `qty ${o.quantity}`, o.customer_name].filter(Boolean).join(" · "),
        timeAgo(o.created_at)), "No orders captured yet.");
  fill("tickets", actions.filter((a) => a.kind === "ticket"), (a) =>
    row(a.summary, [a.severity, a.device_model].filter(Boolean).join(" · "), timeAgo(a.created_at)),
    "No service tickets yet.");
  fill("escalations", actions.filter((a) => a.kind === "escalation"), (a) =>
    row(a.summary, a.detail || "", timeAgo(a.created_at)), "No escalations yet.");
  fill("records", data.records, (r) =>
    row(r.label || r.type, Object.entries(r.payload || {}).map(([k, v]) => `${k}: ${v}`).join(" · "),
        timeAgo(r.created_at)), "No other records yet.");
}

/* ------------------------------------------------------------------ boot */

async function enterDesk() {
  el("login").hidden = true;
  el("desk").hidden = false;
  el("who").textContent = state.user ? `Signed in as ${state.user.username || "demo"}` : "";
  const toolkit = await api("/api/v1/oncall/toolkit");
  state.toolkit = toolkit.actions || [];
  populateToolkit();
  await refresh();
  if (state.timer) clearInterval(state.timer);
  state.timer = setInterval(() => refresh().catch(() => {}), 4000);
}

el("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const err = el("login-error");
  err.hidden = true;
  try {
    await signIn(el("username").value.trim(), el("password").value);
    await enterDesk();
  } catch (e) {
    err.textContent = e.message;
    err.hidden = false;
  }
});
el("action-select").addEventListener("change", renderActionForm);
el("action-submit").addEventListener("click", submitAction);
el("refresh").addEventListener("click", () => refresh().catch(() => {}));
el("signout").addEventListener("click", signOut);

if (state.token) {
  enterDesk().catch(() => signOut());
}
