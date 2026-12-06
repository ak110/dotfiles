import {BASE_PATH, SERVE_HOST} from "./common.js";
import {LegacySettingsError, readBudgetSettings, saveBudgetSetting} from "./settings.js";
import {createSettingsHostRow, hostLabel} from "./settings_view.js";

const engines = {claude: "Claude", codex: "Codex"};
const currencies = {
  usd: new Intl.NumberFormat("ja-JP", {style: "currency", currency: "USD", currencyDisplay: "code"}),
  usdSmall: new Intl.NumberFormat("ja-JP", {
    style: "currency", currency: "USD", currencyDisplay: "code", maximumFractionDigits: 4,
  }),
  jpy: new Intl.NumberFormat("ja-JP", {style: "currency", currency: "JPY", maximumFractionDigits: 0}),
};
const view = document.getElementById("usage-payg");
const dialog = document.getElementById("usage-payg-dialog");
const title = document.getElementById("usage-payg-dialog-heading");
const hostRows = document.getElementById("usage-payg-rows");
const form = document.getElementById("usage-payg-form");
const save = document.getElementById("usage-payg-save");
const cancel = document.getElementById("usage-payg-cancel");
const budgetStatus = document.getElementById("usage-payg-budget-status");
const week = document.getElementById("usage-payg-week");
const remoteHosts = document.getElementById("usage-payg-remote-hosts");
const remoteHostStatus = document.getElementById("usage-payg-remote-host-status");
const remoteEntries = new Map();
let activeHostListReceived = false;
let remoteHostsGeneration = 0;
let budgetGeneration = 0;
let rateRequest;
let rate;
let rateExpiry;
const budgets = {};
let budgetFailures = new Set();
let budgetLoading = false;
let editor;
const savingHosts = new Set();

async function read(path, decode = response => response.json()) {
  const response = await fetch(BASE_PATH + path, {signal: AbortSignal.timeout(10_000)});
  if (!response.ok) throw new Error(response.statusText);
  return decode(response);
}

function currentRate() {
  return rate?.expiresAt > Date.now() ? rate : null;
}

function rateWithExpiry(value, ttl, requestedAt) {
  return value && Number.isFinite(ttl) && ttl > 0 ? {...value, expiresAt: requestedAt + ttl * 1000} : null;
}

function setRate(value) {
  clearTimeout(rateExpiry);
  rate = value;
  if (value) rateExpiry = setTimeout(renderPayg, Math.max(0, value.expiresAt - Date.now()));
}

function amount(value, includeReference = true) {
  if (!Number.isFinite(value)) return "—";
  const usd = value > 0 && value < 0.0001 ? "USD 0.0001未満" :
    (value > 0 && value < 0.01 ? currencies.usdSmall : currencies.usd).format(value);
  const yen = includeReference ? value * currentRate()?.jpy_per_usd : NaN;
  return Number.isFinite(yen) ? `${usd}（約${currencies.jpy.format(yen)}）` : usd;
}

function budgetText(value) {
  if (value === "unlimited") return "無制限";
  if (typeof value !== "string" || !value.trim() || !Number.isFinite(Number(value))) return "—";
  return Number(value) === 0 ? "無効（USD 0）" : amount(Number(value), false);
}

function row(list, label, value) {
  const group = document.createElement("div");
  const term = document.createElement("dt");
  const detail = document.createElement("dd");
  term.textContent = label;
  detail.textContent = value;
  group.append(term, detail);
  list.append(group);
}

function renderNumbers(list, value, unknown, expired) {
  const budget = expired ? undefined : value;
  list.replaceChildren();
  row(list, "今週の推定使用額", budget ? amount(budget.used_usd) : unknown);
  const limit = budget?.budget_usd;
  row(list, "実効予算", !budget ? unknown : budget.unlimited === true ? "無制限" :
    limit === 0 ? `無効（${amount(0)}）` : amount(limit));
  if (Number.isFinite(budget?.remaining_usd)) row(list, "残額", amount(budget.remaining_usd));
}

function makeRemoteEntry(host) {
  const card = document.createElement("article");
  const heading = document.createElement("h4");
  const status = document.createElement("p");
  const columns = document.createElement("div");
  heading.className = "section-heading";
  heading.textContent = host;
  card.setAttribute("aria-label", host);
  status.className = "secondary-text";
  status.setAttribute("role", "status");
  columns.className = "metric-columns";
  const panels = {};
  const sections = {};
  for (const [engine, label] of Object.entries(engines)) {
    const panel = document.createElement("section");
    const header = document.createElement("header");
    const product = document.createElement("h5");
    const list = document.createElement("dl");
    panel.className = "metric-section";
    header.className = "metric-provider";
    product.className = "section-heading";
    product.textContent = label;
    list.className = "metric-details";
    header.append(product);
    panel.append(header, list);
    columns.append(panel);
    panels[engine] = list;
    sections[engine] = panel;
  }
  card.append(heading, status, columns);
  return {host, card, status, columns, panels, sections, values: {}, pending: false, generation: 0, failed: new Set(), legacy: false, error: ""};
}

function renderRemote(entry, now = Date.now()) {
  const failures = [];
  for (const [engine, list] of Object.entries(entry.panels)) {
    const value = entry.values[engine];
    const failed = entry.failed.has(engine);
    const current = value && value.end > now;
    renderNumbers(list, value?.budget, "—", !current);
    // pyfltr: allow-comment 値の無い製品は空のカードを出さず、失敗は下の状態の文だけで示す。
    entry.sections[engine].hidden = !current;
    if (failed) failures.push(engines[engine]);
  }
  entry.columns.hidden = Object.values(entry.sections).every(section => section.hidden);
  if (entry.pending) {
    entry.status.textContent = entry.columns.hidden ? "取得中" : "";
  } else {
    const action = entry.legacy ? "SSH先のatkを更新してください。" : "再取得を試してください。";
    const reason = entry.error ? `${entry.error} ` : "";
    if (failures.length) {
      entry.status.textContent = `${entry.host}の従量課金の額を取得できません（${failures.join("・")}）。${reason}${action}`;
    } else {
      entry.status.textContent = entry.columns.hidden ? "今週の値がありません。" : "";
    }
  }
}

function acceptRemote(entry, data, products) {
  const at = Date.parse(data?.fetched_at);
  for (const engine of products) {
    const budget = data?.payg_budget?.[engine];
    const weekStart = Date.parse(budget?.week_start);
    if (Number.isFinite(at) && Number.isFinite(weekStart) && Number.isFinite(budget.used_usd) &&
        (budget.unlimited === true || Number.isFinite(budget.budget_usd))) {
      entry.values[engine] = {budget, at, end: weekStart + 7 * 86400_000};
      entry.failed.delete(engine);
    } else {
      entry.failed.add(engine);
    }
  }
}

async function updateRemote(host, entry) {
  if (savingHosts.has(host) || entry.pending) return;
  const generation = ++entry.generation;
  entry.pending = true;
  renderRemote(entry);
  let data;
  let failure;
  try {
    data = await readBudgetSettings(host, {retry: true});
  } catch (error) {
    failure = error;
  }
  if (entry.generation !== generation) return;
  entry.pending = false;
  entry.legacy = failure instanceof LegacySettingsError;
  entry.error = entry.legacy ? "" : failure?.message ?? "";
  acceptRemote(entry, data, Object.keys(engines));
  renderRemote(entry);
}

export function updateRemotePaygHosts(hosts, {refresh = false} = {}) {
  if (!refresh && activeHostListReceived) return;
  if (hosts === null) {
    remoteHostStatus.textContent = "登録済み端末を取得できません。再取得を試してください。";
    return;
  }
  if (!Array.isArray(hosts)) return;
  if (refresh) activeHostListReceived = true;
  remoteHostStatus.textContent = "";
  const names = [...new Set(hosts.filter(host => typeof host === "string" && host))];
  for (const [host, entry] of remoteEntries) {
    if (!names.includes(host)) {
      entry.generation++;
      entry.card.remove();
      remoteEntries.delete(host);
    }
  }
  for (const host of names) {
    if (!remoteEntries.has(host)) {
      const entry = makeRemoteEntry(host);
      remoteEntries.set(host, entry);
      remoteHosts.append(entry.card);
      renderRemote(entry);
    }
  }
  if (refresh && document.body.dataset.screen === "usage" && !document.hidden) {
    for (const [host, entry] of remoteEntries) void updateRemote(host, entry);
  }
}

async function refreshRemotePaygHosts() {
  const generation = ++remoteHostsGeneration;
  let hosts;
  try {
    ({hosts} = await read("/api/usage/payg-hosts"));
  } catch {
    hosts = null;
  }
  if (generation === remoteHostsGeneration) updateRemotePaygHosts(hosts, {refresh: true});
}

export function renderPayg() {
  const now = Date.now();
  for (const entry of remoteEntries.values()) renderRemote(entry, now);
  let reset;
  const notices = [];
  for (const engine of Object.keys(engines)) {
    const values = view.querySelector(`[data-payg-engine="${engine}"] dl`);
    const budget = budgets[engine];
    const expired = budget?.resets_at && Date.parse(budget.resets_at) <= now;
    if (budget?.resets_at && !expired && budget.budget_usd > 0) reset = budget.resets_at;
    if (budgetFailures.has(engine)) notices.push(engines[engine]);
    renderNumbers(values, budget, budgetLoading ? "取得中" : "—", expired);
    values.hidden = !budgetLoading && (!budget || expired);
  }
  for (const entry of remoteEntries.values()) {
    for (const value of Object.values(entry.values)) {
      if (!reset && value.end > now && value.budget.budget_usd > 0) reset = new Date(value.end + 9 * 3600_000).toISOString();
    }
  }
  budgetStatus.textContent = notices.length ? `${SERVE_HOST}の従量課金の額を取得できません（${notices.join("・")}）。再取得を試してください。` : "";
  week.textContent = reset ? `次の区切り: ${reset.slice(0, 10)} 0:00（日本時間）` : "";
}

export function usePaygSnapshot(snapshot, requestedAt) {
  if (!snapshot) return;
  for (const engine of Object.keys(engines)) {
    if (!budgets[engine] && snapshot.budgets?.[engine] && Number.isFinite(snapshot.budget_observed_at?.[engine])) {
      budgets[engine] = snapshot.budgets[engine];
    }
  }
  if (!budgetGeneration) budgetFailures = new Set(snapshot.budget_failures ?? []);
  if (!rateRequest && rate === undefined && snapshot.rate) setRate(rateWithExpiry(snapshot.rate, snapshot.rate_ttl, requestedAt));
  renderPayg();
}

async function updateBudget() {
  const generation = ++budgetGeneration;
  budgetLoading = true;
  renderPayg();
  try {
    const result = await read("/api/usage/payg-budget");
    if (generation !== budgetGeneration) return;
    budgetFailures = new Set();
    for (const engine of Object.keys(engines)) {
      if (result[engine] && Object.keys(result[engine]).length) {
        budgets[engine] = result[engine];
      } else {
        budgetFailures.add(engine);
      }
    }
  } catch {
    if (generation !== budgetGeneration) return;
    budgetFailures = new Set(Object.keys(engines));
  }
  budgetLoading = false;
  renderPayg();
}

function updateRate() {
  if (rateRequest) return rateRequest;
  const requestedAt = Date.now();
  rateRequest = read("/api/usage/exchange-rate", async response => {
    const result = await response.json();
    return rateWithExpiry(result.rate, Number(response.headers.get("X-Atk-Rate-Ttl")), requestedAt);
  }).then(setRate, () => setRate(null)).finally(() => {
    rateRequest = undefined;
    renderPayg();
  });
  renderPayg();
  return rateRequest;
}

export function updatePayg() {
  void refreshRemotePaygHosts();
  return Promise.all([updateBudget(), updateRate()]);
}

function editorStatus(row, message, failed = false) {
  row.result.setAttribute("role", failed ? "alert" : "status");
  row.result.textContent = failed ? `${hostLabel(row.host)}: ${message}` : message;
}

function hasDraft(row) {
  return row.saved !== undefined && row.saved !== row.input.value;
}

function updateSave(state) {
  if (editor !== state) return;
  save.disabled = state.saving || ![...state.rows.values()].some(
    row => !row.input.disabled && hasDraft(row),
  );
}

function addHost(state, host) {
  if (state.rows.has(host)) return;
  const {wrapper, value, label} = createSettingsHostRow(host, hostLabel(host));
  const input = document.createElement("input");
  const note = document.createElement("p");
  const result = document.createElement("p");
  const retry = document.createElement("button");
  const suffix = state.rows.size;
  input.id = `usage-payg-value-${suffix}`;
  label.htmlFor = input.id;
  note.id = `usage-payg-note-${suffix}`;
  note.className = "secondary-text";
  result.id = `usage-payg-result-${suffix}`;
  result.setAttribute("role", "status");
  result.tabIndex = -1;
  input.setAttribute("aria-describedby", `usage-payg-value-help ${note.id} ${result.id}`);
  input.hidden = true;
  input.required = true;
  input.readOnly = state.saving;
  retry.type = "button";
  retry.className = "button-secondary";
  retry.textContent = "再取得";
  retry.hidden = true;
  value.classList.add("payg-budget-field");
  value.append(input, note, result, retry);
  hostRows.append(wrapper);
  const row = {host, input, note, result, retry};
  state.rows.set(host, row);
  input.addEventListener("input", () => updateSave(state));
  retry.addEventListener("click", () => { void loadHost(state, row, {retry: true}); });
  void loadHost(state, row);
}

async function loadHost(state, row, {retry = false, onReadFailure} = {}) {
  if (row.loading) return false;
  const keepInput = hasDraft(row);
  row.loading = true;
  row.input.disabled = true;
  row.retry.setAttribute("aria-disabled", "true");
  editorStatus(row, "取得中");
  updateSave(state);
  try {
    const data = await readBudgetSettings(row.host, {retry});
    if (editor !== state || !dialog.open) return false;
    if (!row.host) {
      const hosts = Array.isArray(data.hosts) ? data.hosts : [];
      for (const host of hosts) {
        if (typeof host === "string" && host) addHost(state, host);
      }
    }
    const setting = data.settings?.[state.key];
    if (!setting || typeof setting.saved !== "string") throw new Error(setting?.error || "週予算を取得できません。");
    const readOnly = setting.error || setting.read_only;
    row.saved = setting.saved;
    if (!keepInput) row.input.value = setting.saved;
    row.note.textContent = setting.saved !== setting.effective
      ? `使用中の値: ${budgetText(setting.effective)}${setting.source ? `（${setting.source}）` : ""}` : "";
    row.input.hidden = false;
    row.input.disabled = Boolean(readOnly);
    if (!readOnly && document.activeElement === row.retry) row.input.focus();
    row.retry.hidden = true;
    editorStatus(row, setting.error || (setting.read_only ? "この端末の値は編集できません。" : ""), Boolean(readOnly));
    return data;
  } catch (error) {
    if (editor === state && dialog.open) {
      onReadFailure?.(error);
      editorStatus(row, error.message || "週予算を取得できません。", true);
      row.retry.hidden = false;
    }
    return false;
  } finally {
    row.loading = false;
    row.retry.removeAttribute("aria-disabled");
    updateSave(state);
  }
}

function openEditor(engine) {
  const status = view.querySelector(`[data-payg-engine="${engine}"] .payg-save-status`);
  const state = {engine, key: `${engine}_payg_weekly_budget_usd`, rows: new Map(), saving: false, status};
  editor = state;
  title.textContent = `${engines[engine]}の週予算`;
  status.textContent = "";
  hostRows.replaceChildren();
  dialog.showModal();
  addHost(state, "");
}

async function saveHost(state, row) {
  const input = row.input.value;
  editorStatus(row, "");
  try {
    await saveBudgetSetting(row.host, state.key, input, row.saved);
  } catch (error) {
    if (error.status === 409) await loadHost(state, row);
    editorStatus(row, error.message || "保存できませんでした。", true);
    return {saved: false};
  }
  row.saved = input;
  const entry = remoteEntries.get(row.host);
  if (entry) {
    entry.generation++;
    entry.pending = false;
    entry.legacy = false;
    entry.error = "";
  }
  const readBack = await loadHost(state, row, {retry: Boolean(row.host), onReadFailure: error => {
    if (entry) {
      entry.legacy = error instanceof LegacySettingsError;
      entry.error = entry.legacy ? "" : error.message;
    }
  }});
  if (entry && remoteEntries.get(row.host) === entry) {
    acceptRemote(entry, readBack, [state.engine]);
    renderRemote(entry);
  }
  if (readBack) editorStatus(row, "保存しました。");
  if (!row.host) void updateBudget();
  return {saved: true, readBack};
}

async function submit(event) {
  event.preventDefault();
  const state = editor;
  if (!state || state.saving) return;
  const rows = [...state.rows.values()].filter(row => !row.input.disabled && hasDraft(row));
  if (!rows.length) return;
  state.saving = true;
  cancel.disabled = true;
  for (const row of rows) savingHosts.add(row.host);
  for (const row of state.rows.values()) row.input.readOnly = true;
  save.textContent = "保存中";
  updateSave(state);
  try {
    const outcomes = await Promise.all(rows.map(row => saveHost(state, row)));
    const firstFailure = outcomes.findIndex(outcome => !outcome.saved);
    if (firstFailure !== -1) {
      const failed = rows[firstFailure];
      failed.result.focus({preventScroll: true});
      failed.result.scrollIntoView({block: failed.retry.hidden ? "center" : "start", inline: "nearest"});
      return;
    }
    dialog.close();
    const hosts = rows.map(row => hostLabel(row.host)).join("、");
    state.status.textContent = `${engines[state.engine]}の週予算を保存しました（${hosts}）。`;
    state.status.scrollIntoView({block: "nearest", inline: "nearest"});
  } finally {
    for (const row of rows) savingHosts.delete(row.host);
    state.saving = false;
    cancel.disabled = false;
    for (const row of state.rows.values()) row.input.readOnly = false;
    save.textContent = "保存";
    updateSave(state);
  }
}

export function initializePayg() {
  document.getElementById("usage-payg-local-host").textContent = SERVE_HOST;
  for (const engine of Object.keys(engines)) {
    view.querySelector(`[data-payg-edit="${engine}"]`).addEventListener("click", () => openEditor(engine));
  }
  renderPayg();
  form.addEventListener("submit", submit);
  cancel.addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", event => {
    if (editor?.saving) event.preventDefault();
  });
  dialog.addEventListener("close", () => { if (!dialog.open) editor = null; });
}
