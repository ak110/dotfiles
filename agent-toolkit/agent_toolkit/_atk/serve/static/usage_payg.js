import {BASE_PATH, formatDisplayTime, SERVE_HOST} from "./common.js";
import {readBudgetSettings, saveBudgetSetting} from "./settings.js";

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

export function renderPayg() {
  const now = Date.now();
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
    const budgetUsd = budget?.budget_usd;
    values.replaceChildren();
    const known = budget ? amount(budget.used_usd) : unknown;
    row(values, expired ? "前週の推定使用額" : "今週の推定使用額", known);
    row(values, expired ? "前回の実効予算" : "実効予算", !budget ? unknown : budget.unlimited === true ? "無制限" :
      budgetUsd === 0 ? `無効（${amount(0)}）` : amount(budgetUsd));
    if (!expired && Number.isFinite(budget?.remaining_usd)) row(values, "残額", amount(budget.remaining_usd));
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
  return Promise.all([updateBudget(), updateRate()]);
}

function status(text, failed = false) {
  message.setAttribute("role", failed ? "alert" : "status");
  message.textContent = text;
}

async function loadSettings({preserveInput = false, retryHost = false} = {}) {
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
    return true;
  } catch (error) {
    if (dialog.open && generation === settingsGeneration) {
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
  input.disabled = save.disabled = cancel.disabled = target.disabled = engineChoice.disabled = true;
  save.textContent = "保存中";
  status("");
  try {
    await saveBudgetSetting(host, key, raw, saved);
    const readBack = await loadSettings();
    dialog.close();
    saveStatus.hidden = false;
    saveStatus.textContent = `${engines[editing]}の週予算を${host || SERVE_HOST}に保存しました。${readBack ? "" : " 最新の設定を取得できませんでした。"}`;
    if (!host) void updateBudget();
  } catch (error) {
    if (error.status === 409) await loadSettings({preserveInput: true});
    status(error.message || "保存できませんでした。", true);
  } finally {
    saving = false;
    save.textContent = "保存";
    target.disabled = cancel.disabled = engineChoice.disabled = false;
    input.disabled = save.disabled = saved === undefined;
  }
}

export function initializePayg() {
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
