// Interfaccia del Bridge: obiettivi, cronologia in tempo reale, direttive, stop, azioni.
// Tutto il testo arriva nel DOM con textContent: nessun HTML generato dai contenuti.

const $ = (sel) => document.querySelector(sel);
const STATUS = { running: "in corso", waiting: "in attesa", completed: "completato", failed: "fallito", stopped: "fermato" };

const state = { goals: [], selected: null, events: new Map(), lastSeq: 0, actions: [], selectedAction: null };

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const c of children) if (c != null) node.append(c);
  return node;
}

async function api(path, options = {}) {
  const res = await fetch(path, options);
  const body = res.headers.get("content-type")?.includes("json") ? await res.json() : await res.text();
  if (!res.ok) throw new Error(body?.detail || body || res.statusText);
  return body;
}

function time(iso) {
  return new Date(iso).toLocaleTimeString("it-IT", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function pretty(value) {
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}

// ------------------------------------------------------------------ obiettivi

async function loadGoals() {
  state.goals = await api("/api/goals");
  renderGoalList();
  if (state.selected) renderGoalHead();
}

function renderGoalList() {
  const list = $("#goal-list");
  list.replaceChildren(...state.goals.map((g) => el("li", {
    class: g.goal_id === state.selected ? "selected" : "",
    onclick: () => selectGoal(g.goal_id),
  },
    el("span", { class: "title", text: g.text.split("\n")[0] }),
    el("span", { class: `badge s-${g.status}`, text: STATUS[g.status] || g.status }),
    el("span", { class: "muted", text: new Date(g.created_at).toLocaleString("it-IT") }),
  )));
}

function renderGoalHead() {
  const g = state.goals.find((x) => x.goal_id === state.selected);
  if (!g) return;
  $("#goal-title").textContent = g.text.split("\n")[0];
  const badge = $("#goal-status");
  badge.textContent = STATUS[g.status] || g.status;
  badge.className = `badge s-${g.status}`;
  $("#goal-model-label").textContent = g.model ? `modello: ${g.model}` : "";
  $("#goal-stop").disabled = !g.active;
}

async function selectGoal(goalId) {
  state.selected = goalId;
  $("#goal-empty").hidden = true;
  $("#goal-detail").hidden = false;
  renderGoalList();
  renderGoalHead();
  const events = await api(`/api/events?goal_id=${encodeURIComponent(goalId)}&limit=10000`);
  state.events.set(goalId, events);
  renderTimeline();
}

function renderEvent(e) {
  const d = e.data;
  const meta = (label) => el("div", { class: "meta" }, el("span", { text: time(e.time) }), el("span", { text: label }));
  switch (e.type) {
    case "bridge.goal.created":
      return el("li", { class: "ev user" }, meta("obiettivo"), el("div", { class: "body", text: d.text }));
    case "bridge.directive.added":
      return el("li", { class: "ev user" }, meta("direttiva"), el("div", { class: "body", text: d.text }));
    case "bridge.agent.message":
      if (!d.content) return null;
      return el("li", { class: "ev" }, meta(`agente · ${d.model || ""}`), el("div", { class: "body", text: d.content }));
    case "bridge.tool.called":
      return el("li", { class: "ev tool", "data-call": d.call_id },
        el("details", {},
          el("summary", {}, el("strong", { text: d.tool }), el("span", { class: "muted", text: `  ${time(e.time)} · in esecuzione` })),
          el("pre", { text: pretty(d.arguments) })));
    case "bridge.goal.status":
      return el("li", { class: `ev${d.status === "failed" ? " error" : ""}` },
        meta("stato"), el("div", { class: "body" }, el("span", { class: `badge s-${d.status}`, text: STATUS[d.status] || d.status }), d.summary ? el("div", { text: d.summary }) : null));
    case "bridge.error":
      return el("li", { class: "ev error" }, meta("errore"), el("div", { class: "body", text: d.message }));
    case "bridge.action.registered":
      return el("li", { class: "ev" }, meta("azione registrata"), el("div", { class: "body", text: `${d.action_id} ${d.version}` }));
    default:
      return null;
  }
}

function attachResult(timeline, e) {
  const d = e.data;
  const item = timeline.querySelector(`[data-call="${CSS.escape(d.call_id)}"]`);
  if (!item) return;
  const summary = item.querySelector("summary .muted");
  summary.textContent = `  ${d.is_error ? "errore" : "ok"}${d.duration_ms != null ? ` · ${(d.duration_ms / 1000).toFixed(1)} s` : ""}`;
  if (d.is_error) item.classList.add("error");
  item.querySelector("details").append(el("pre", { text: pretty(d.result) }));
}

function renderTimeline() {
  const timeline = $("#timeline");
  timeline.replaceChildren();
  for (const e of state.events.get(state.selected) || []) appendToTimeline(timeline, e);
  timeline.lastElementChild?.scrollIntoView({ block: "end" });
}

function appendToTimeline(timeline, e) {
  if (e.type === "bridge.tool.completed") return attachResult(timeline, e);
  const node = renderEvent(e);
  if (node) timeline.append(node);
}

// ------------------------------------------------------------------ eventi in tempo reale

function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/api/events/stream?after=${state.lastSeq}`);
  let refresh = null;
  ws.onmessage = (msg) => {
    const e = JSON.parse(msg.data);
    state.lastSeq = Math.max(state.lastSeq, e.seq);
    const known = e.subject && state.events.get(e.subject);
    if (known && !(known.length && known[known.length - 1].seq >= e.seq)) {
      known.push(e);
      if (e.subject === state.selected) {
        const timeline = $("#timeline");
        const atBottom = timeline.parentElement.scrollHeight - timeline.parentElement.scrollTop - timeline.parentElement.clientHeight < 80;
        appendToTimeline(timeline, e);
        if (atBottom) timeline.lastElementChild?.scrollIntoView({ block: "end" });
      }
    }
    if (e.type.startsWith("bridge.goal.") || e.type === "bridge.stop.requested") {
      clearTimeout(refresh);
      refresh = setTimeout(loadGoals, 150);
    }
    if (e.type.startsWith("bridge.machine.")) {
      clearTimeout(state.machineRefresh);
      state.machineRefresh = setTimeout(() => { loadMachines(); showMachines(); }, 200);
    }
    if (e.type.startsWith("bridge.action.")) {
      clearTimeout(state.actionRefresh);
      state.actionRefresh = setTimeout(loadActions, 300);
    }
  };
  ws.onclose = () => setTimeout(connect, 2000);
}

// ------------------------------------------------------------------ macchine

async function loadMachines() {
  const listed = await api("/api/machines");
  $("#machine-list").replaceChildren(...listed.machines.map((m) =>
    el("li", {},
      el("span", { class: "title", text: m.name }),
      el("span", { class: `badge ${m.kind === "locale" ? "s-completed" : "s-running"}`, text: m.kind || "" }),
      m.default ? el("span", { class: "badge", text: "predefinita" }) : null,
      el("span", { class: "muted", text: [m.os, m.hostname, m.architecture].filter(Boolean).join(" · ") }))));
  if (!listed.machines.length) $("#machine-list").replaceChildren(el("li", { class: "muted", text: "Nessuna macchina collegata." }));
  const tokens = await api("/api/machines/tokens");
  $("#token-list").replaceChildren(...tokens.map((t) =>
    el("li", {},
      el("span", { class: "title", text: t.label || "token" }),
      el("span", { class: "muted", text: new Date(t.created_at).toLocaleString("it-IT") }),
      el("button", { class: "danger", text: "Revoca", onclick: async () => {
        await api(`/api/machines/tokens/${t.id}`, { method: "DELETE" });
        loadMachines();
      } }))));
}

$("#new-token").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const created = await api("/api/machines/tokens", {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ label: $("#token-label").value }),
  });
  const proto = location.protocol === "https:" ? "wss" : "ws";
  $("#token-command").textContent =
    `python -m bridge_runtime --connect ${proto}://${location.host}/api/machines/connect --token ${created.token}`;
  $("#token-result").hidden = false;
  $("#token-label").value = "";
  loadMachines();
});

// ------------------------------------------------------------------ azioni

async function loadActions() {
  state.actions = await api("/api/actions");
  const list = $("#action-list");
  list.replaceChildren(...state.actions.map((a) => {
    const latest = a.versions[a.versions.length - 1];
    return el("li", { class: a.id === state.selectedAction ? "selected" : "", onclick: () => selectAction(a.id) },
      el("span", { class: "title", text: a.id }),
      el("span", { class: `badge ${latest.status === "registered" ? "s-completed" : "s-waiting"}`, text: latest.status === "registered" ? "registrata" : "bozza" }),
      el("span", { class: "muted", text: `v${latest.version}` }));
  }));
}

async function selectAction(id, version) {
  state.selectedAction = id;
  await loadActions();
  const box = $("#action-detail");
  $("#action-empty").hidden = true;
  box.hidden = false;
  box.replaceChildren(el("p", { class: "muted", text: "Caricamento..." }));
  let a;
  try {
    a = await api(`/api/actions/${encodeURIComponent(id)}${version ? `?version=${encodeURIComponent(version)}` : ""}`);
  } catch (err) {
    // una bozza mai registrata va chiesta per versione esatta
    const known = state.actions.find((x) => x.id === id);
    const last = known?.versions[known.versions.length - 1]?.version;
    if (!version && last) return selectAction(id, last);
    box.replaceChildren(el("p", { class: "error", text: err.message }));
    return;
  }
  const m = a.manifest;
  box.replaceChildren(
    el("h1", { text: `${a.id} ${a.version}` }),
    el("span", { class: `badge ${a.status === "registered" ? "s-completed" : "s-waiting"}`, text: a.status === "registered" ? "registrata" : "bozza" }),
    el("p", { text: m.description }),
    el("div", { class: "kv" },
      el("span", { class: "muted", text: "tipo" }), el("span", { text: m.kind }),
      el("span", { class: "muted", text: "entrypoint" }), el("span", { text: m.entrypoint }),
      el("span", { class: "muted", text: "sistemi" }), el("span", { text: m.compatibility.os.join(", ") }),
      el("span", { class: "muted", text: "dipendenze" }), el("span", { text: [...(m.dependencies.python || []), ...(m.dependencies.system || [])].join(", ") || "nessuna" }),
      el("span", { class: "muted", text: "creata da" }), el("span", { text: m.provenance.created_by }),
      el("span", { class: "muted", text: "versioni" }), el("span", {}, ...a.versions.map((v) => el("button", { onclick: () => selectAction(id, v.version), text: `${v.version}${v.status === "registered" ? "" : " (bozza)"}` })))),
    el("h2", { text: "Parametri" }), el("pre", { text: pretty(m.parameters) }),
    el("h2", { text: "Output" }), el("pre", { text: pretty(m.outputs) }),
    el("h2", { text: "Verifiche" }),
    a.verifications.length
      ? el("ul", {}, ...a.verifications.map((v) => el("li", {},
          el("span", { class: `badge ${v.passed ? "s-completed" : "s-failed"}`, text: v.passed ? "superata" : "fallita" }),
          el("span", { text: `${v.machine_id} (${v.os}) · ${new Date(v.at).toLocaleString("it-IT")}` }),
          el("details", {}, el("summary", { text: "output" }), el("pre", { text: v.output_excerpt })))))
      : el("p", { class: "muted", text: "Nessuna verifica." }),
    el("h2", { text: "File" }),
    ...a.files.map((f) => el("details", {}, el("summary", { text: `${f.path} (${f.size_bytes} byte)` }), el("pre", { text: f.content ?? "[binario o troppo grande]" }))),
  );
}

// ------------------------------------------------------------------ comandi

$("#new-goal").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const error = $("#new-goal-error");
  error.hidden = true;
  const form = new FormData();
  form.append("text", $("#goal-text").value);
  if ($("#goal-model").value.trim()) form.append("model", $("#goal-model").value.trim());
  for (const f of $("#goal-files").files) form.append("files", f);
  try {
    const { goal_id } = await api("/api/goals", { method: "POST", body: form });
    $("#goal-text").value = "";
    $("#goal-files").value = "";
    await loadGoals();
    await selectGoal(goal_id);
  } catch (err) {
    error.textContent = err.message;
    error.hidden = false;
  }
});

$("#directive").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const input = $("#directive-text");
  if (!input.value.trim() || !state.selected) return;
  await api(`/api/goals/${state.selected}/directives`, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ text: input.value }),
  });
  input.value = "";
});

$("#goal-stop").addEventListener("click", () => state.selected && api(`/api/goals/${state.selected}/stop`, { method: "POST" }));
$("#stop-all").addEventListener("click", () => api("/api/stop", { method: "POST" }));

for (const tab of document.querySelectorAll(".tab")) {
  tab.addEventListener("click", () => {
    for (const t of document.querySelectorAll(".tab")) t.classList.toggle("active", t === tab);
    $("#view-goals").hidden = tab.dataset.view !== "goals";
    $("#view-actions").hidden = tab.dataset.view !== "actions";
    $("#view-machines").hidden = tab.dataset.view !== "machines";
    if (tab.dataset.view === "actions") loadActions();
    if (tab.dataset.view === "machines") loadMachines();
  });
}

function showMachines() {
  api("/api/machines").then((listed) => {
    const names = listed.machines.map((m) => m.name);
    const model = state.config?.default_model ? ` · modello: ${state.config.default_model}` : " · nessun modello predefinito";
    $("#runtime").textContent = `macchine: ${names.length ? names.join(", ") : "nessuna"}${model}`;
  }).catch(() => {});
}

// ------------------------------------------------------------------ avvio

(async () => {
  const config = await api("/api/config");
  state.config = config;
  showMachines();
  await loadGoals();
  // parte dalla fine del log: la cronologia di un obiettivo si carica quando lo si apre
  state.lastSeq = config.last_seq;
  connect();
})();
