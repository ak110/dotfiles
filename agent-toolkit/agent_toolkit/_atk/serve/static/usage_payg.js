import {BASE_PATH, SERVE_HOST} from "./common.js";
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
const dialog = document.getElementById("usage-payg-dialog");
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
const week = document.getElementById("usage-payg-week");
let budgetGeneration = 0;
let settingsGeneration = 0;
let ratePending = false;
let rate;
let budgets;
let budgetObservedAt;
let budgetLoading = true;
let editing;
let saved;
let saving = false;

async function read(path) {
  const response = await fetch(BASE_PATH + path, {signal: AbortSignal.timeout(10_000)});
  if (!response.ok) throw new Error(response.statusText);
  return response.json();
}

function amount(value) {
  if (!Number.isFinite(value)) return "不明";
  const usd = value > 0 && value < 0.0001 ? "USD 0.0001未満" :
    (value > 0 && value < 0.01 ? currencies.usdSmall : currencies.usd).format(value);
  const yen = value * rate?.jpy_per_usd;
  return Number.isFinite(yen) ? `${usd}（約${currencies.jpy.format(yen)}）` : usd;
}

function budgetText(value) {
  if (value === "unlimited") return "無制限";
  if (typeof value !== "string" || !value.trim() || !Number.isFinite(Number(value))) return "不明";
  return Number(value) === 0 ? "無効（USD 0）" : amount(Number(value));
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

function render() {
  for (const engine of Object.keys(engines)) {
    const values = view.querySelector(`[data-payg-engine="${engine}"] dl`);
    const budget = budgets?.[engine];
    const budgetUsd = budget?.budget_usd;
    values.replaceChildren();
    const known = budgetLoading && !budgets ? "取得中" : amount(budget?.used_usd);
    row(values, "今週の推定使用額", known);
    row(values, "実効予算", budgetLoading && !budgets ? "取得中" : budget?.unlimited === true ? "無制限" :
      budgetUsd === 0 ? `無効（${amount(0)}）` : amount(budgetUsd));
    if (Number.isFinite(budget?.remaining_usd)) row(values, "残額", amount(budget.remaining_usd));
  }
  const reset = budgets?.claude?.resets_at || budgets?.codex?.resets_at;
  week.textContent = reset ? `次の区切り: ${reset.slice(0, 10)} 0:00（日本時間）` : "";
  const reference = document.getElementById("usage-payg-reference");
  reference.replaceChildren();
  if (rate) {
    const source = document.createElement("a");
    source.textContent = "欧州中央銀行";
    source.href = sourceUrl;
    reference.append("円額は参考値（", source, `、${rate.reference_date}基準）。`);
  } else {
    reference.textContent = rate === undefined ? "円換算の参考値を取得中。" : "円換算の参考値を取得できません。";
  }
}

async function updateBudget() {
  const generation = ++budgetGeneration;
  budgetLoading = true;
  render();
  try {
    const result = await read("/api/usage/payg-budget");
    if (generation !== budgetGeneration) return;
    budgets = result;
    budgetObservedAt = new Intl.DateTimeFormat("ja-JP", {timeStyle: "short"}).format(new Date());
    budgetStatus.textContent = "";
  } catch {
    if (generation !== budgetGeneration) return;
    budgetStatus.textContent = budgetObservedAt ?
      `従量課金の最新額を取得できません。前回（${budgetObservedAt}）の値を表示しています。` :
      "従量課金の計上額を取得できません。";
  }
  budgetLoading = false;
  render();
}

async function updateRate() {
  if (ratePending) return;
  ratePending = true;
  try {
    rate = (await read("/api/usage/exchange-rate")).rate ?? null;
  } catch {
    rate = null;
  } finally {
    ratePending = false;
  }
  render();
}

export function updatePayg() {
  void updateBudget();
  void updateRate();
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
  view.querySelector(`[data-payg-engine="${engine}"] .payg-notice`).textContent = "";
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
  input.disabled = save.disabled = cancel.disabled = target.disabled = true;
  save.textContent = "保存中";
  status("");
  try {
    await saveBudgetSetting(host, key, raw, saved);
    const readBack = await loadSettings();
    const notice = view.querySelector(`[data-payg-engine="${editing}"] .payg-notice`);
    dialog.close();
    notice.textContent = `${host || SERVE_HOST}に保存しました。${readBack ? "" : " 最新の設定を取得できませんでした。"}`;
    notice.scrollIntoView({block: "nearest"});
    if (!host) void updateBudget();
  } catch (error) {
    if (error.status === 409) await loadSettings({preserveInput: true});
    status(error.message || "保存できませんでした。", true);
  } finally {
    saving = false;
    save.textContent = "保存";
    target.disabled = cancel.disabled = false;
    input.disabled = save.disabled = saved === undefined;
  }
}

export function initializePayg() {
  view.querySelectorAll("[data-payg-engine] button").forEach(button => {
    button.addEventListener("click", () => openEditor(button.closest("[data-payg-engine]").dataset.paygEngine));
  });
  render();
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
