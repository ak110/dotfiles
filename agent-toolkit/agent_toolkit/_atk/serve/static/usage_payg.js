import {BASE_PATH, formatDisplayTime, SERVE_HOST} from "./common.js";
import {LegacySettingsError, readBudgetSettings, saveBudgetSetting} from "./settings.js";

const engines = {claude: "Claude", codex: "Codex"};
const sourceUrl = "https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/index.en.html";
const currencies = {
  usd: new Intl.NumberFormat("ja-JP", {style: "currency", currency: "USD", currencyDisplay: "code"}),
  usdSmall: new Intl.NumberFormat("ja-JP", {
    style: "currency", currency: "USD", currencyDisplay: "code", maximumFractionDigits: 4,
  }),
  jpy: new Intl.NumberFormat("ja-JP", {style: "currency", currency: "JPY", maximumFractionDigits: 0}),
};
const view = document.getElementById("usage-payg");
const changeBudget = document.getElementById("usage-payg-change");
const dialog = document.getElementById("usage-payg-dialog");
const engineChoice = document.getElementById("usage-payg-engine");
const title = document.getElementById("usage-payg-dialog-heading");
const target = document.getElementById("usage-payg-target");
const input = document.getElementById("usage-payg-value");
const savedValue = document.getElementById("usage-payg-saved");
const effective = document.getElementById("usage-payg-effective");
const form = document.getElementById("usage-payg-form");
const save = document.getElementById("usage-payg-save");
const cancel = document.getElementById("usage-payg-cancel");
const message = document.getElementById("usage-payg-message");
const retry = document.getElementById("usage-payg-retry");
const budgetStatus = document.getElementById("usage-payg-budget-status");
const saveStatus = document.getElementById("usage-payg-save-status");
const week = document.getElementById("usage-payg-week");
const remoteHosts = document.getElementById("usage-payg-remote-hosts");
const remoteHostStatus = document.getElementById("usage-payg-remote-host-status");
const remoteEntries = new Map();
let activeHostListReceived = false;
let remoteHostsGeneration = 0;
let budgetGeneration = 0;
let settingsGeneration = 0;
let rateRequest;
let rate;
let rateExpiry;
const budgets = {};
const observations = {};
let budgetFailures = new Set();
let budgetLoading = false;
let editing;
let saved;
let saving = false;
let savingHost;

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
  if (!Number.isFinite(value)) return "不明";
  const usd = value > 0 && value < 0.0001 ? "USD 0.0001未満" :
    (value > 0 && value < 0.01 ? currencies.usdSmall : currencies.usd).format(value);
  const yen = includeReference ? value * currentRate()?.jpy_per_usd : NaN;
  return Number.isFinite(yen) ? `${usd}（約${currencies.jpy.format(yen)}）` : usd;
}

function budgetText(value) {
  if (value === "unlimited") return "無制限";
  if (typeof value !== "string" || !value.trim() || !Number.isFinite(Number(value))) return "不明";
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

function renderNumbers(list, budget, unknown, expired) {
  list.replaceChildren();
  row(list, expired ? "前週の推定使用額" : "今週の推定使用額", budget ? amount(budget.used_usd) : unknown);
  const limit = budget?.budget_usd;
  row(list, expired ? "前回の実効予算" : "実効予算", !budget ? unknown : budget.unlimited === true ? "無制限" :
    limit === 0 ? `無効（${amount(0)}）` : amount(limit));
  if (!expired && Number.isFinite(budget?.remaining_usd)) row(list, "残額", amount(budget.remaining_usd));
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
  }
  card.append(heading, status, columns);
  return {card, status, panels, values: {}, pending: false, generation: 0, failed: new Set(), legacy: false};
}

function renderRemote(entry, now = Date.now()) {
  const failures = [];
  for (const [engine, list] of Object.entries(entry.panels)) {
    const value = entry.values[engine];
    const failed = entry.failed.has(engine);
    const unknown = entry.pending ? "—" : failed ? "不明" : "未取得";
    renderNumbers(list, value?.budget, unknown, value && value.end <= now);
    if (value) row(list, failed || entry.pending ? "前回の取得時刻" : "取得時刻", formatDisplayTime(value.at));
    if (failed) failures.push(engines[engine]);
  }
  if (entry.pending) {
    entry.status.textContent = Object.keys(entry.values).length ? "再取得中。前回の値を表示しています。" : "取得中";
  } else {
    const action = entry.legacy ? "SSH先のatkを更新してください。" : "再取得を試してください。";
    entry.status.textContent = failures.length ? `${failures.join("・")}の従量課金を取得できません。${action}` : "";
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
  if (host === savingHost || entry.pending) return;
  const generation = ++entry.generation;
  entry.pending = true;
  renderRemote(entry);
  let data;
  let legacy = false;
  try {
    data = await readBudgetSettings(host, {retry: true});
  } catch (error) {
    legacy = error instanceof LegacySettingsError;
  }
  if (entry.generation !== generation) return;
  entry.pending = false;
  entry.legacy = legacy;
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
    if (budget?.resets_at && !expired) reset = budget.resets_at;
    const failed = budgetFailures.has(engine);
    const observed = observations[engine];
    if (failed || observed?.cached) {
      const previous = budget && observed ? `前回（${formatDisplayTime(observed.at)}）の値を表示しています。` : "";
      const failure = failed ? (previous ? "従量課金の最新額を取得できません。" : "従量課金の計上額を取得できません。") : "";
      notices.push(`${engines[engine]}: ${failure}${previous}`);
    }
    const unknown = budgetLoading ? "取得中" : failed ? "不明" : "未取得";
    renderNumbers(values, budget, unknown, expired);
    if (budget && observed) row(values, "取得時刻", formatDisplayTime(observed.at));
  }
  budgetStatus.textContent = notices.join(" ");
  week.textContent = reset ? `次の区切り: ${reset.slice(0, 10)} 0:00（日本時間）` : "";
  const reference = document.getElementById("usage-payg-reference");
  reference.replaceChildren();
  const validRate = currentRate();
  if (validRate) {
    const source = document.createElement("a");
    source.textContent = "欧州中央銀行";
    source.href = sourceUrl;
    reference.append("円額は参考値（", source, `、${validRate.reference_date}基準）。`);
  } else {
    reference.textContent = rateRequest ? "円換算の参考値を取得中。" :
      rate ? "円換算の参考値の有効期限が過ぎたため、USDで表示しています。" :
        rate === undefined ? "円換算の参考値は未取得です。" : "円換算の参考値を取得できません。";
  }
}

export function usePaygSnapshot(snapshot, requestedAt) {
  if (!snapshot) return;
  for (const engine of Object.keys(engines)) {
    if (!budgets[engine] && snapshot.budgets?.[engine] && Number.isFinite(snapshot.budget_observed_at?.[engine])) {
      budgets[engine] = snapshot.budgets[engine];
      observations[engine] = {at: snapshot.budget_observed_at[engine] * 1000, cached: true};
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
        observations[engine] = {at: Date.now(), cached: false};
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

function status(text, failed = false) {
  message.setAttribute("role", failed ? "alert" : "status");
  message.textContent = text;
}

async function loadSettings({preserveInput = false, retryHost = false, onReadFailure} = {}) {
  const generation = ++settingsGeneration;
  const host = target.value;
  const key = `${editing}_payg_weekly_budget_usd`;
  saved = undefined;
  save.disabled = input.disabled = true;
  if (!preserveInput) input.value = "";
  savedValue.textContent = effective.textContent = "取得中";
  retry.setAttribute("aria-disabled", "true");
  if (!retryHost) retry.hidden = true;
  status("");
  try {
    const data = await readBudgetSettings(host, {retry: retryHost});
    if (!dialog.open || generation !== settingsGeneration) return false;
    if (!host) {
      const hosts = Array.isArray(data.hosts) ? data.hosts : [];
      target.replaceChildren(new Option(`起動元（${SERVE_HOST}）`, ""),
        ...hosts.filter(name => typeof name === "string" && name).map(name => new Option(name, name)));
    }
    const setting = data.settings?.[key];
    if (!setting || typeof setting.saved !== "string") throw new Error(setting?.error || "保存値を確認できません。");
    saved = setting.saved;
    savedValue.textContent = budgetText(setting.saved);
    effective.textContent = `${budgetText(setting.effective)}${setting.source ? `（${setting.source}）` : ""}`;
    if (setting.error || setting.read_only) {
      status(setting.error || "この端末の値は編集できません。", true);
      return false;
    }
    if (!preserveInput) input.value = setting.saved;
    save.disabled = input.disabled = false;
    if (retryHost && document.activeElement === retry) input.focus();
    retry.hidden = true;
    status("");
    return data;
  } catch (error) {
    if (dialog.open && generation === settingsGeneration) {
      onReadFailure?.(error);
      savedValue.textContent = effective.textContent = "不明";
      status(error.message || "設定を取得できません。", true);
      retry.hidden = false;
      retry.removeAttribute("aria-disabled");
    }
    return false;
  }
}

function openEditor(engine) {
  editing = engine;
  title.textContent = `${engines[engine]}の週予算を変更`;
  saveStatus.textContent = "";
  saveStatus.hidden = true;
  target.replaceChildren(new Option(`起動元（${SERVE_HOST}）`, ""));
  dialog.showModal();
  void loadSettings();
}

async function submit(event) {
  event.preventDefault();
  if (saving || saved === undefined) return;
  const host = target.value;
  const key = `${editing}_payg_weekly_budget_usd`;
  const raw = input.value;
  saving = true;
  savingHost = host;
  input.disabled = save.disabled = cancel.disabled = target.disabled = engineChoice.disabled = true;
  save.textContent = "保存中";
  status("");
  try {
    await saveBudgetSetting(host, key, raw, saved);
    const entry = remoteEntries.get(host);
    if (entry) {
      entry.generation++;
      entry.pending = false;
      entry.legacy = false;
    }
    const readBack = await loadSettings({retryHost: Boolean(host), onReadFailure: error => {
      if (entry) entry.legacy = error instanceof LegacySettingsError;
    }});
    if (entry && remoteEntries.get(host) === entry) {
      acceptRemote(entry, readBack, [editing]);
      renderRemote(entry);
    }
    dialog.close();
    saveStatus.hidden = false;
    saveStatus.textContent = `${engines[editing]}の週予算を${host || SERVE_HOST}に保存しました。${readBack ? "" : " 最新の設定を取得できませんでした。"}`;
    if (!host) void updateBudget();
  } catch (error) {
    if (error.status === 409) await loadSettings({preserveInput: true});
    status(error.message || "保存できませんでした。", true);
  } finally {
    saving = false;
    savingHost = undefined;
    save.textContent = "保存";
    target.disabled = cancel.disabled = engineChoice.disabled = false;
    input.disabled = save.disabled = saved === undefined;
  }
}

export function initializePayg() {
  document.getElementById("usage-payg-local-host").textContent = `起動元（${SERVE_HOST}）`;
  changeBudget.addEventListener("click", () => openEditor(engineChoice.value));
  engineChoice.addEventListener("change", () => {
    editing = engineChoice.value;
    title.textContent = `${engines[editing]}の週予算を変更`;
    void loadSettings();
  });
  renderPayg();
  form.addEventListener("submit", submit);
  target.addEventListener("change", () => { void loadSettings(); });
  retry.addEventListener("click", () => {
    if (retry.getAttribute("aria-disabled") !== "true") void loadSettings({retryHost: true});
  });
  cancel.addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", event => {
    if (saving) event.preventDefault();
  });
  dialog.addEventListener("close", () => { settingsGeneration++; });
}
