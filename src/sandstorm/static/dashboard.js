// The server owns the run history. Credentials and filters live only in this page.
const byId = id => document.getElementById(id);
const filters = [...document.querySelectorAll("[data-filter]")];
const statusNames = { running: "Running", completed: "Completed", error: "Failed", stopped: "Stopped" };
const originNames = { slack: "Slack", api: "API", trigger: "Trigger" };
const clock = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
const date = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" });
let runs = [];
let filter = "all";
let key = "";
let selected = null;
let requestedStop = false;
let pending = null;
let timer;

const money = amount => Number.isFinite(amount) ? "$" + amount.toFixed(4) : "—";

function duration(seconds) {
  if (!Number.isFinite(seconds)) return "—";
  seconds = Math.round(seconds * 10) / 10;
  if (seconds < 60) return seconds.toFixed(1) + "s";
  return Math.floor(seconds / 60) + "m " + Math.floor(seconds % 60) + "s";
}

function status(run) {
  return run.status === "error" && /^cancelled\b/i.test(run.error) ? "stopped" : run.status;
}

function makeRow(run) {
  const row = byId("row").content.firstElementChild.cloneNode(true);
  const started = new Date(run.started_at);
  const stamp = Number.isFinite(started.getTime())
    ? date.format(started) + " · " + clock.format(started) : "—";
  const request = row.querySelector("button");
  request.querySelector("span").textContent = run.prompt || "Request";
  request.querySelector("code").textContent = run.id;
  request.dataset.id = run.id;
  request.setAttribute("aria-haspopup", "dialog");
  request.addEventListener("click", () => showDetails(run));
  const badge = row.querySelector(".badge");
  badge.dataset.state = status(run);
  badge.textContent = statusNames[status(run)] || "Unknown";
  [
    originNames[run.origin], run.model, duration(run.duration_secs), money(run.cost_usd), stamp
  ].forEach((value, i) => { row.cells[i + 2].textContent = value || "—"; });
  return row;
}

function render() {
  const source = byId("origin").value;
  const term = byId("search").value.trim().toLowerCase();
  const matches = runs.filter(run =>
    (source === "all" || run.origin === source) &&
    [run.prompt, run.model, run.id].some(value => value?.toLowerCase().includes(term))
  );
  const totals = { all: matches.length };
  for (const run of matches) {
    const state = status(run);
    totals[state] = (totals[state] || 0) + 1;
  }
  for (const button of filters) {
    const name = button.dataset.filter;
    button.setAttribute("aria-pressed", String(filter === name));
    button.querySelector("strong").textContent = totals[name] ?? 0;
  }
  const visible = filter === "all" ? matches : matches.filter(run => status(run) === filter);
  const amounts = visible.map(run => run.cost_usd).filter(Number.isFinite);
  byId("cost").textContent = amounts.length ? money(amounts.reduce((a, b) => a + b)) : "—";
  const count = visible.length + " of " + runs.length + (runs.length === 1 ? " run" : " runs");
  if (byId("count").textContent !== count) byId("count").textContent = count;
  byId("empty").hidden = runs.length !== 0;
  byId("tools").hidden = runs.length === 0;
  byId("no-results").hidden = !runs.length || !!visible.length;
  byId("history").hidden = visible.length === 0;
  const focused = document.activeElement?.dataset.id;
  const rows = visible.map(makeRow);
  byId("rows").replaceChildren(...rows);
  if (focused && runs.length) {
    const index = visible.findIndex(run => run.id === focused);
    const next = index === -1 ? byId("search") : rows[index].querySelector(".request");
    next.focus({ preventScroll: true });
    next.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
}

function resetFilters() {
  filter = "all";
  byId("search").value = "";
  byId("origin").value = "all";
}

function request(path, method = "GET", signal) {
  return fetch(path, {
    method,
    signal,
    cache: "no-store",
    redirect: "error",
    headers: key ? { Authorization: "Bearer " + key } : {},
  });
}

function lock(message = "") {
  clearTimeout(timer);
  pending?.abort();
  key = "";
  runs = [];
  if (byId("detail").open) byId("detail").close();
  resetFilters();
  render();
  byId("lock").hidden = byId("monitor").hidden = byId("sync").hidden = true;
  byId("unlock").hidden = false;
  byId("notice").textContent = message;
  byId("retry").hidden = true;
  const unsafe = !window.isSecureContext;
  byId("key").disabled = byId("unlock").querySelector(".primary").disabled = unsafe;
  if (unsafe) byId("notice").textContent = "Open this page over HTTPS or localhost to enter an API key.";
  else byId("key").focus();
}

function schedule() {
  clearTimeout(timer);
  if (document.hidden || selected || !byId("unlock").hidden || byId("live").ariaPressed !== "true") return;
  timer = setTimeout(refresh, runs.some(run => run.status === "running") ? 5000 : 15000);
}

async function refresh() {
  if (pending || byId("detail").open) return;
  clearTimeout(timer);
  const controller = new AbortController();
  pending = controller;
  const timeout = setTimeout(() => controller.abort(), 12000);
  byId("refresh").disabled = true;
  try {
    const response = await request("/runs?view=summary&limit=200", "GET", controller.signal);
    if (response.status === 401) {
      lock(key ? "That key was rejected. Check the key for this server." : "");
      return;
    }
    if (!response.ok) throw new Error();
    const next = await response.json();
    if (controller.signal.aborted) return;
    if (!Array.isArray(next)) throw new Error();
    const wasLocked = !byId("unlock").hidden;
    byId("lock").hidden = !key;
    byId("unlock").hidden = byId("retry").hidden = true;
    byId("monitor").hidden = byId("sync").hidden = false;
    byId("notice").textContent = "";
    byId("updated").textContent = "Updated " + clock.format(new Date());
    if (!runs.length || JSON.stringify(next) !== JSON.stringify(runs)) {
      runs = next;
      render();
    }
    if (wasLocked) byId("live").focus();
  } catch {
    if (controller.signal.aborted && (selected || !byId("unlock").hidden && !key)) return;
    byId("notice").textContent = runs.length
      ? "Couldn’t refresh. These runs are from the last successful update."
      : "Couldn’t load run history. Check the connection to this server.";
    byId("retry").hidden = false;
  } finally {
    pending = null;
    clearTimeout(timeout);
    byId("refresh").disabled = false;
    schedule();
  }
}

function showDetails(run) {
  // Keep the snapshot and its invoker stable until the dialog closes.
  clearTimeout(timer);
  pending?.abort();
  selected = run;
  requestedStop = false;
  byId("detail-title").textContent = statusNames[status(run)] + " run";
  byId("prompt").textContent = run.prompt || "Request";
  byId("error").hidden = !run.error;
  byId("error").textContent = run.error || "";
  const feedback = { positive: "Helpful", negative: "Not helpful" };
  const fields = {
    "Run ID": run.id, "Source": originNames[run.origin],
    "Started": new Date(run.started_at).toLocaleString(), "Model": run.model,
    "Input files": run.files_count, "Turns": run.num_turns,
    "Duration": duration(run.duration_secs), "Reported cost": money(run.cost_usd),
    "Feedback": feedback[run.feedback],
  };
  byId("fields").replaceChildren();
  for (const [label, value] of Object.entries(fields)) {
    const dt = document.createElement("dt");
    const dd = document.createElement("dd");
    dt.textContent = label;
    dd.textContent = value ?? "—";
    byId("fields").append(dt, dd);
  }
  byId("outcome").textContent = "";
  byId("stop").hidden = run.status !== "running";
  byId("confirm").hidden = true;
  byId("detail").showModal();
}

byId("close").onclick = () => byId("detail").close();
byId("detail").onclose = () => {
  selected = null;
  for (const id of ["prompt", "error", "fields", "outcome"]) byId(id).replaceChildren();
  if (byId("unlock").hidden && (requestedStop || byId("live").ariaPressed === "true")) refresh();
};
byId("copy").onclick = async () => {
  try {
    await navigator.clipboard.writeText(selected.id);
    byId("outcome").textContent = "Run ID copied.";
  } catch {
    byId("outcome").textContent = "Select the run ID above to copy it manually.";
  }
};
byId("stop").onclick = () => {
  byId("stop").hidden = true;
  byId("confirm").hidden = false;
  byId("keep").focus();
};
byId("keep").onclick = () => {
  byId("confirm").hidden = true;
  byId("stop").hidden = false;
  byId("stop").focus();
};
byId("cancel").onclick = async () => {
  const target = selected;
  requestedStop = true;
  byId("confirm").hidden = true;
  byId("close").focus();
  byId("outcome").textContent = "Requesting stop…";
  try {
    const response = await request("/runs/" + encodeURIComponent(target.id) + "/cancel", "POST");
    if (selected !== target) return;
    if (response.status === 401) return lock("Unlock the page to manage runs.");
    if (!response.ok && ![404, 409].includes(response.status)) throw new Error();
    byId("outcome").textContent = response.ok
      ? "Stop requested. Check the final status in run history."
      : "This run is no longer active on this server.";
  } catch {
    if (selected === target) {
      byId("outcome").textContent = "Couldn’t confirm the stop. Refresh to check the run.";
    }
  }
};

byId("unlock").onsubmit = event => {
  event.preventDefault();
  if (pending || !window.isSecureContext) return;
  key = byId("key").value.trim();
  byId("key").value = "";
  byId("key").type = "password";
  byId("show").setAttribute("aria-pressed", "false");
  refresh();
};
byId("show").onclick = () => {
  const show = byId("key").type === "password";
  byId("key").type = show ? "text" : "password";
  byId("show").setAttribute("aria-pressed", String(show));
};
byId("lock").onclick = () => lock();
byId("search").oninput = byId("origin").onchange = render;
byId("reset").onclick = () => {
  resetFilters();
  render();
  byId("search").focus();
};
for (const button of filters) {
  button.onclick = () => {
    filter = button.dataset.filter;
    render();
  };
}
byId("live").onclick = () => {
  const enabled = byId("live").ariaPressed !== "true";
  byId("live").setAttribute("aria-pressed", String(enabled));
  if (enabled) refresh();
  else clearTimeout(timer);
};
byId("refresh").onclick = byId("retry").onclick = refresh;
document.addEventListener("visibilitychange", () => {
  clearTimeout(timer);
  if (!document.hidden && byId("unlock").hidden && byId("live").ariaPressed === "true") refresh();
});
window.addEventListener("pagehide", () => { if (key) lock(); });
refresh();
