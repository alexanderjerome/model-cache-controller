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

function bytes(value) {
  return Number.isFinite(value) ? `${(value / 1024 ** 3).toFixed(1)} GiB` : "unknown";
}

async function operation(host, key, action, include = [], mirrorFrom = null, directory = null) {
  const separator = key.indexOf(":");
  await api("jobs", "POST", {host, provider: key.slice(0, separator), model: key.slice(separator + 1), action, include,
    mirror_from: mirrorFrom || null, directory: directory || null});
  await refresh();
  notice(`Queued ${action} on ${host}.`);
}

function render() {
  const hosts = one("#hosts");
  hosts.replaceChildren();
  for (const [name, config] of Object.entries(snapshot.config.hosts)) {
    const reported = snapshot.status[name];
    const recent = reported && Date.now() / 1000 - reported.seen < 90;
    const card = el("article", undefined, "host");
    const title = el("h2", name);
    title.append(el("span", recent ? "Seen recently" : "No recent check-in", recent ? "pill" : "pill offline"));
    card.append(title, el("code", (config.directories || [config.directory]).join(" · ")),
      el("p", config.idle_seconds ? `Idle retention · ${config.idle_seconds}s` : "Manual removal"));
    if (config.controller_identity) card.append(el("p", `Controller identity · ${config.controller_identity}`));
    if (config.routes?.length) card.append(el("p", `Preferred routes · ${config.routes.join(" → ")}`));
    if (reported?.route) card.append(el("p", `Active route · ${reported.route}`));
    if (config.max_cache_bytes !== undefined || config.min_free_bytes !== undefined) {
      const managed = reported?.storage?.managed_bytes;
      card.append(el("p", `Cache budget · ${config.max_cache_bytes === undefined ? "unlimited" : bytes(config.max_cache_bytes)} · used ${bytes(managed)} · free-space reserve ${bytes(config.min_free_bytes || 0)}`));
    }
    if (reported?.storage?.free_bytes) card.append(el("p", `Disk free · ${Object.entries(reported.storage.free_bytes).map(([path, size]) => `${path}: ${bytes(size)}`).join(" · ")}`));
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
    line(`${job.host} · ${job.action} · ${job.key}`,
      `${job.state}${job.state === "running" ? ` · ${bytes(job.bytes || 0)} staged in cold storage` : ""}${job.detail ? " · " + job.detail : ""}`)));
  empty(jobs, "No operations yet.");
  for (const select of all(".host-select")) {
    const previous = select.value;
    select.replaceChildren(...Object.keys(snapshot.config.hosts).map(name => new Option(name, name)));
    if (Object.hasOwn(snapshot.config.hosts, previous)) select.value = previous;
  }
  if (!configDirty) one("#config textarea").value = JSON.stringify(snapshot.config, null, 2);
  const tokens = one("#tokens");
  tokens.replaceChildren(...Object.entries(snapshot.tokens).map(([name, token]) =>
    line(name, token.host, button("Revoke", async () => {
      if (!confirm(`Revoke ${name}?`)) return;
      await api("tokens", "DELETE", {name});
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
  data.include.split(/\r?\n/).map(pattern => pattern.trim()).filter(Boolean), data.mirror_from.trim(), data.directory.trim()));
form("#mint", async data => {
  const result = await api("tokens", "POST", data);
  one("#minted input").value = result.token;
  one("#minted").hidden = false;
  await refresh();
});
form("#pairing", async data => {
  const result = await api("pairings", "POST", data);
  one("#pairing-link input").value = `${location.origin}/pair#${result.code}`;
  one("#pairing-link").hidden = false;
});
form("#search", async data => {
  const results = one("#results");
  results.replaceChildren(el("p", "Searching Hugging Face and Ollama…"));
  const groups = await Promise.allSettled(["huggingface", "ollama"].map(provider =>
    api(`search?${new URLSearchParams({provider, q: data.query})}`)));
  results.replaceChildren();
  groups.forEach((group, index) => {
    const label = index === 0 ? "Hugging Face" : "Ollama";
    results.append(el("h3", label));
    if (group.status === "rejected") {
      results.append(el("p", group.reason.message));
      return;
    }
    if (!group.value.length) results.append(el("p", "No matching models."));
    for (const model of group.value) {
      const detail = el("span", "Storage and hardware: not yet estimated");
      const modelRow = line(model.model, label, button("Estimate", async () => {
        detail.textContent = "Checking model metadata…";
        try {
          const info = await api(`details?${new URLSearchParams({provider: model.provider, model: model.model})}`);
          detail.textContent = info.bytes ? `Cold storage ≥ ${bytes(info.bytes)} · suggested GPU memory ≥ ${bytes(info.bytes * 1.25)} plus context/KV cache; CPU offload may use RAM · ${info.variant}` : "Size unavailable; check model files before staging.";
        } catch (error) { detail.textContent = `Estimate unavailable: ${error.message}`; }
      }), button("Select", () => {
        one("#stage [name=provider]").value = model.provider;
        one("#stage [name=model]").value = model.model;
        one("#stage [name=host]").focus();
      }));
      modelRow.firstChild.append(detail);
      results.append(modelRow);
    }
  });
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
if (location.pathname === "/pair") {
  const code = location.hash.slice(1);
  history.replaceState(null, "", "/pair");
  one("main nav").hidden = true;
  for (const page of all(".view")) page.hidden = true;
  if (code) perform(null, async () => {
    const result = await api("pair", "POST", {code});
    one("#paired-url").value = location.origin;
    one("#paired-token").value = result.token;
    one("#pair-result").hidden = false;
  });
  else notice("Pairing code missing.");
} else perform(null, refresh);
if (location.pathname !== "/pair") setInterval(() => {
  if (adminToken && document.visibilityState === "visible") perform(null, refresh);
}, 3000);
