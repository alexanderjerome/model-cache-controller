"use strict";

const one = selector => document.querySelector(selector);
const all = selector => [...document.querySelectorAll(selector)];
let adminToken = "";
let snapshot;
let configDirty = false;

function el(tag, value, className) {
  const element = document.createElement(tag);
  if (value !== undefined) element.textContent = value;
  if (className) element.className = className;
  return element;
}

function notice(message) {
  one("#notice").textContent = message;
  one("#notice").hidden = !message;
}

async function api(path, method = "GET", payload) {
  const headers = {};
  if (adminToken) headers.Authorization = `Bearer ${adminToken}`;
  if (payload !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(`/api/${path}`, {method, headers, body: JSON.stringify(payload)});
  const data = await response.json();
  if (!response.ok) {
    if (response.status === 401) one("#login").hidden = false;
    throw new Error(data.error || response.statusText);
  }
  return data;
}

function button(label, callback, className = "secondary") {
  const value = el("button", label, className);
  value.type = "button";
  value.onclick = async () => perform(value, callback);
  return value;
}

async function perform(button, callback) {
  if (button) button.disabled = true;
  try { await callback(); } catch (error) { notice(error.message); }
  finally { if (button) button.disabled = false; }
}

function line(title, detail, ...actions) {
  const row = el("div", undefined, "item");
  const text = el("div");
  text.append(el("div", title), el("small", detail));
  row.append(text);
  if (actions.length) {
    const group = el("div", undefined, "actions");
    group.append(...actions);
    row.append(group);
  }
  return row;
}

function empty(container, label) {
  if (!container.children.length) container.append(el("p", label));
}

async function operation(host, key, action, include = []) {
  const separator = key.indexOf(":");
  const job = await api("jobs", "POST", {host, provider: key.slice(0, separator), model: key.slice(separator + 1), action, include});
  await refresh();
  notice(job.state === "pending" ? `Requested ${action} on ${host}. Approval pending.` : `Queued ${action} on ${host}.`);
}

function render() {
  const admin = snapshot.role === "admin";
  for (const item of all(".admin-only, [data-view=configuration]")) item.hidden = !admin;
  one("#owner-field").hidden = !admin || !adminToken;
  const engine = one("#engines");
  const selected = engine.value;
  engine.replaceChildren(new Option("All engines", "all"), ...snapshot.engines.map(name => new Option(name, name)));
  if (snapshot.engines.includes(selected)) engine.value = selected;
  const requests = one("#requests");
  requests.replaceChildren(...Object.values(snapshot.requests).reverse().map(row => {
    const actions = admin && row.state === "pending" ? ["approve", "deny"].map(decision =>
      button(decision === "approve" ? "Approve" : "Deny", async () => {
        await api("decisions", "POST", {id: row.id, decision});
        await refresh();
      }, decision === "approve" ? "" : "danger")) : [];
    return line(`${row.host} · ${row.action} · ${row.key}`,
      `${row.requested_by} · ${row.state}${row.decided_by ? " · " + row.decided_by : ""}`, ...actions);
  }));
  empty(requests, "No model requests yet.");
  const hosts = one("#hosts");
  hosts.replaceChildren();
  for (const [name, config] of Object.entries(snapshot.config.hosts)) {
    const reported = snapshot.status[name];
    const recent = reported && Date.now() / 1000 - reported.seen < 90;
    const card = el("article", undefined, "host");
    const title = el("h2", name);
    title.append(el("span", recent ? "Seen recently" : "No recent check-in", recent ? "pill" : "pill offline"));
    card.append(title, el("code", config.directory),
      el("p", config.idle_seconds ? `Idle retention · ${config.idle_seconds}s` : "Manual removal"));
    if (reported?.error) card.append(el("p", reported.error));
    const models = el("div");
    for (const [key, model] of Object.entries(reported?.models || {})) {
      if (!model || !Number.isFinite(model.last_used)) continue;
      models.append(line(key, model.pending ? "Staging incomplete" : `Last used ${new Date(model.last_used * 1000).toLocaleString()}`,
        ...(model.pending ? [] : [button("Touch", () => operation(name, key, "touch"))]),
        button("Remove", () => {
          if (confirm(`Remove ${key} from ${name}?`)) return operation(name, key, "remove");
        }, "danger")));
    }
    empty(models, "No staged models reported.");
    card.append(models);
    hosts.append(card);
  }
  empty(hosts, "Add a host in Configuration to get started.");
  const jobs = one("#jobs");
  jobs.replaceChildren(...Object.values(snapshot.jobs).reverse().slice(0, 30).map(job =>
    line(`${job.host} · ${job.action} · ${job.key}`, `${job.state}${job.detail ? " · " + job.detail : ""}`)));
  empty(jobs, "No operations yet.");
  for (const select of all(".host-select")) {
    const previous = select.value;
    select.replaceChildren(...Object.keys(snapshot.config.hosts).map(name => new Option(name, name)));
    if (Object.hasOwn(snapshot.config.hosts, previous)) select.value = previous;
  }
  if (!configDirty) one("#config textarea").value = JSON.stringify(snapshot.config, null, 2);
  const tokens = one("#tokens");
  tokens.replaceChildren(...Object.entries(snapshot.tokens).map(([name, token]) =>
    line(name, token.host || `Member · ${token.owner}`, button("Revoke", async () => {
      if (!confirm(`Revoke ${name}?`)) return;
      await api(token.owner ? "agent-tokens" : "tokens", "DELETE", {name});
      one("#minted input").value = "";
      one("#minted").hidden = true;
      await refresh();
    }, "danger"))));
  empty(tokens, "No client tokens minted.");
}

async function refresh() {
  snapshot = await api("state");
  one("#connection").textContent = "Controller connected";
  one("#login").hidden = true;
  render();
}

function form(selector, run) {
  one(selector).onsubmit = event => {
    event.preventDefault();
    perform(event.submitter, () => run(Object.fromEntries(new FormData(event.target))));
  };
}

for (const tab of all("nav button")) {
  tab.onclick = () => {
    for (const candidate of all("nav button")) candidate.removeAttribute("aria-current");
    tab.setAttribute("aria-current", "page");
    for (const page of all(".view")) page.hidden = page.id !== tab.dataset.view;
  };
}

form("#login", async data => {
  adminToken = data.token;
  one("#login").reset();
  await refresh();
  notice("");
});
form("#config", async data => {
  await api("config", "PUT", JSON.parse(data.json));
  configDirty = false;
  await refresh();
  notice("Configuration applied.");
});
form("#stage", data => operation(data.host, `${data.provider}:${data.model}`, "add",
  data.include.split(/\r?\n/).map(pattern => pattern.trim()).filter(Boolean)));
form("#mint", async data => {
  const result = await api("tokens", "POST", data);
  one("#minted input").value = result.token;
  one("#minted").hidden = false;
  await refresh();
});
form("#mint-agent", async data => {
  const result = await api("agent-tokens", "POST", data);
  one("#minted input").value = result.token;
  one("#minted").hidden = false;
  await refresh();
});
form("#search", async data => {
  const results = one("#results");
  results.replaceChildren(el("p", "Searching model registries…"));
  const params = new URLSearchParams({provider: data.provider, q: data.query});
  if (data.task) params.set("task", data.task);
  if (data.max_gb) params.set("max_bytes", String(Math.floor(Number(data.max_gb) * 1e9)));
  try {
    const found = await api(`search?${params}`);
    results.replaceChildren();
    for (const [name, error] of Object.entries(found.errors || {})) results.append(el("p", `${name} · ${error}`));
    for (const model of found.results || found) {
      const stats = [model.provider, model.task];
      if (model.size_bytes !== null) stats.push(`${(model.size_bytes / 1e9).toFixed(2)} GB · ${model.size_basis || "reported size"}`);
      if (model.downloads !== null) stats.push(`${model.downloads.toLocaleString()} downloads`);
      if (model.likes !== null) stats.push(`${model.likes.toLocaleString()} likes`);
      const actions = [];
      if (model.stage_provider) actions.push(button("Select", () => {
        one("#stage [name=provider]").value = model.stage_provider;
        one("#stage [name=model]").value = model.model;
        one("#stage [name=host]").focus();
      }));
      if (model.official_url) {
        const link = el("a", "Official page");
        link.href = model.official_url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        actions.push(link);
      }
      const row = line(model.model, stats.filter(Boolean).join(" · "), ...actions);
      if (model.description) row.firstChild.append(el("p", model.description));
      results.append(row);
    }
    empty(results, "No matching models.");
  } catch (error) {
    results.replaceChildren(el("p", error.message));
  }
});
one("#refresh").onclick = () => perform(one("#refresh"), refresh);
one("#config textarea").oninput = () => { configDirty = true; };
one("#export").onclick = () => {
  if (!snapshot) return;
  const url = URL.createObjectURL(new Blob([JSON.stringify(snapshot.config, null, 2) + "\n"],
    {type: "application/json"}));
  const link = el("a");
  link.href = url;
  link.download = "model-cache.json";
  link.click();
  URL.revokeObjectURL(url);
};
perform(null, refresh);
