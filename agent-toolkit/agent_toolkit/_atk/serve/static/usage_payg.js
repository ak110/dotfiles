import {orderedHosts, BASE_PATH, SERVE_HOST, formatDisplayTime, formatUsd, readWithRetries, recentlyObserved, textWithIdentifiers} from "./common.js";
import {LegacySettingsError, readBudgetSettings, saveBudgetSetting} from "./settings.js";
import {createSettingsHostRow, hostLabel} from "./settings_parts.js";
import {DAY, appendForecast, element, forecast, percent, resetTime, rowHead, values, warned, windowTrack} from "./usage_display.js";

const engines = {claude: "Claude", codex: "Codex"};
const currencies = {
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
const remoteHostStatus = document.getElementById("usage-payg-remote-host-status");
const remoteEntries = new Map();
let activeHostListReceived = false;
let hostListFailed = false;
let hostListTime;
let remoteHostsGeneration = 0;
let budgetGeneration = 0;
let rateRequest;
let rate;
let rateExpiry;
const budgets = {};
const budgetTimes = {};
// pyfltr: allow-comment 自端末の使用額を観測した時刻（秒）。見込みの算出に使う。
const budgetObservedAt = {};
let budgetFailures = new Set();
let budgetLoading = false;
let editor;
const savingHosts = new Set();

async function read(path, decode = response => response.json()) {
  const response = await fetch(BASE_PATH + path, {signal: AbortSignal.timeout(30_000)});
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

function amount(value) {
  return Number.isFinite(value) ? formatUsd(value) : "—";
}

function budgetText(value) {
  if (value === "unlimited") return "無制限";
  if (typeof value !== "string" || !value.trim() || !Number.isFinite(Number(value))) return "—";
  return Number(value) === 0 ? "無効（USD 0）" : amount(Number(value));
}

// pyfltr: allow-comment 週の使用額と予算を、サブスクリプションの枠と同じ形式（使用率、週の目盛りと経過、次回リセット、見込み）で示す。
// pyfltr: allow-comment 判断に使う使用額と上限との比を先に置き、円の目安は行の末尾の補足に下げる。残額は2つの値から読めるため示さない。
// pyfltr: allow-comment timing.endは週の終わり、timing.observedは使用額を観測した時刻（どちらも秒）。分からなければ期間と見込みを示さない。
function hostRow(id, hosts, budget, waiting, account = "", timing = {}) {
  const row = element("article", "", "list-row metric-row payg-host-row");
  row.dataset.paygHost = hosts.join(" ");
  if (account) row.dataset.paygAccount = account;
  const names = hosts.map(hostLabel).join("・");
  const heading = element("h6", account ? `${account}（${names}）` : names);
  heading.id = id;
  heading.tabIndex = -1;
  const reading = element("p", "", "metric-reading");
  if (!budget) {
    reading.textContent = waiting;
    row.append(rowHead(heading, ""), reading);
    return row;
  }
  const now = Date.now() / 1000;
  const end = Number.isFinite(timing.end) && timing.end > now ? timing.end : NaN;
  const limit = budget.budget_usd;
  const limited = budget.unlimited !== true && limit > 0;
  const ratio = limited ? budget.used_usd / limit : NaN;
  const status = budget.unlimited === true ? "週予算 無制限" : limit === 0 ? "週予算 無効" : "";
  row.append(rowHead(heading, limited ? `使用率 ${percent.format(ratio)}` : status));
  reading.textContent = limited ? `${amount(budget.used_usd)} / ${amount(limit)}` : amount(budget.used_usd);
  row.append(reading);
  const prediction = limited ?
    forecast({used_percent: 100 * ratio, resets_at: end, duration_seconds: 7 * DAY, observed_at: timing.observed}, now) :
    {kind: "missing"};
  // pyfltr: allow-comment 週の目盛りは期間が分かる行にだけ描く（週の長さを渡さなければ目盛りを描かない）。
  const duration = Number.isFinite(end) ? 7 * DAY : undefined;
  windowTrack(row, `${heading.textContent}の週予算`, limited ? Math.min(100, 100 * ratio) : null, duration, end, now, warned(prediction));
  if (Number.isFinite(end)) values(row, [["次回リセット", resetTime(end, now)]]);
  appendForecast(row, id, prediction, limited);
  const yen = budget.used_usd * currentRate()?.jpy_per_usd;
  if (Number.isFinite(yen)) row.append(element("p", `使用額の目安 約${currencies.jpy.format(yen)}`, "secondary-text payg-reference"));
  return row;
}

function limitOf(budget) {
  return budget.unlimited === true || !Number.isFinite(budget.budget_usd) ? Infinity : budget.budget_usd;
}

function settingText(budget) {
  return budget.unlimited === true ? "無制限" : budgetText(String(budget.budget_usd));
}

// pyfltr: allow-comment 予算判定と同じく、使用額は全端末の合計、上限は全端末の設定値の最小値で示す。
function sharedBudget(members) {
  const used = members.reduce((total, member) => total + (member.budget.own_used_usd ?? member.budget.used_usd), 0);
  const limit = Math.min(...members.map(member => limitOf(member.budget)));
  return Number.isFinite(limit) ? {used_usd: used, budget_usd: limit, unlimited: false} : {used_usd: used, unlimited: true};
}

// pyfltr: allow-comment 同じアカウントの端末は同じ週を数えるため、週の終わりは分かる端末の値を使い、観測時刻は最も新しい端末の時刻とする。
function sharedTiming(members) {
  const end = members.map(member => member.end).find(Number.isFinite);
  const observed = Math.max(...members.map(member => member.observed).filter(Number.isFinite));
  return {end, observed: Number.isFinite(observed) ? observed : undefined};
}

function weekEnd(budget) {
  const end = Date.parse(budget?.resets_at ?? "");
  if (Number.isFinite(end)) return end / 1000;
  const start = Date.parse(budget?.week_start ?? "");
  return Number.isFinite(start) ? start / 1000 + 7 * DAY : undefined;
}

function note(text) {
  const paragraph = Object.assign(document.createElement("p"), {className: "secondary-text payg-share-note"});
  paragraph.append(...textWithIdentifiers(text));
  return paragraph;
}

// pyfltr: allow-comment 同じアカウント名の端末は予算判定で使用額を合算するため、1行にまとめて合計を示す。
// pyfltr: allow-comment 今週の値が無い端末は判定と同じく最後に取得した値で合算し、注記は値の有無でなく遠隔取得の状態から決める。
// pyfltr: allow-comment 取得中なら取得中と、取得に失敗したなら確認不能と最終取得時刻を添える。合算できる値も無い失敗は合計から除いて失敗と示す。
function accountRows(engine, members) {
  const accountOf = member => member.budget?.account || remoteAccount(member.host, engine);
  const localAccount = budgets[engine]?.account;
  const byHost = new Map(members.map(member => [member.host, member]));
  // pyfltr: allow-comment 端末ごとに今回の応答の値か保存済みの値かを先に1つ選び、選んだ値のアカウントで組に分ける。
  // pyfltr: allow-comment 保存済みの値は、応答の値が無いか、失敗して保存済みより古い値しか無い端末にだけ使う。
  if (localAccount && members.some(member => accountOf(member) === localAccount)) {
    for (const peer of budgets[engine].peers ?? []) {
      const member = byHost.get(peer.host);
      const stored = {
        budget: {...peer, account: localAccount}, staleAt: peer.fetched_at * 1000, end: weekEnd(budgets[engine]), observed: peer.fetched_at,
      };
      if (!member) byHost.set(peer.host, {host: peer.host, ...stored});
      else if (!member.budget || (member.stale && member.at < stored.staleAt)) Object.assign(member, stored);
    }
  }
  const accounts = new Set([...byHost.values()].map(accountOf).filter(Boolean));
  for (const entry of remoteEntries.values()) {
    if (!byHost.has(entry.host) && accounts.has(remoteAccount(entry.host, engine))) byHost.set(entry.host, {host: entry.host});
  }
  const groups = new Map();
  for (const host of orderedHosts([...remoteEntries.keys(), ...byHost.keys()])) {
    const member = byHost.get(host);
    if (!member) continue;
    const account = accountOf(member);
    const key = account ? `account:${account}` : `host:${member.host}`;
    if (!groups.has(key)) groups.set(key, {account, members: []});
    groups.get(key).members.push(member);
  }
  const shown = [];
  const rowId = () => `usage-payg-${engine}-${shown.length}`;
  for (const {account, members: group} of groups.values()) {
    if (group.length === 1) {
      shown.push(hostRow(rowId(), [group[0].host], group[0].budget, "取得中", "", group[0]));
      continue;
    }
    for (const member of group) {
      if (member.stale && member.staleAt === undefined) member.staleAt = member.at;
      member.state = remoteState(member.host, engine);
    }
    const valued = group.filter(member => member.budget);
    const waiting = group.filter(member => !member.budget && member.state !== "failed");
    const failed = group.filter(member => !member.budget && member.state === "failed");
    const row = valued.length ?
      hostRow(rowId(), group.map(member => member.host), sharedBudget(valued), "", account, sharedTiming(valued)) :
      hostRow(rowId(), group.map(member => member.host), undefined, waiting.length ? "取得中" : "取得できません", account);
    const limits = valued.map(member => limitOf(member.budget));
    if (new Set(limits).size > 1) {
      const values = valued.map(member => `${hostLabel(member.host)} ${settingText(member.budget)}`).join("、");
      row.append(note(`設定不一致: 端末ごとの週予算が異なります（${values}）。最小の週予算で判定します。`));
    }
    const names = items => items.map(member => hostLabel(member.host)).join("・");
    const stale = valued.filter(item => item.staleAt !== undefined);
    const loading = stale.filter(member => member.state === "loading");
    if (loading.length) row.append(note(`${names(loading)}は取得中です。保存済みの使用額で合算しています。`));
    for (const member of stale.filter(item => item.state === "failed")) {
      row.append(note(`${hostLabel(member.host)}は確認不能（最終取得 ${formatDisplayTime(member.staleAt)}）。最後に取得した使用額で合算しています。`));
    }
    if (valued.length && waiting.length) row.append(note(`${names(waiting)}の使用額は取得中のため、合計に含めていません。`));
    if (valued.length && failed.length) row.append(note(`${names(failed)}の使用額を取得できないため、合計に含めていません。`));
    shown.push(row);
  }
  return shown;
}

// pyfltr: allow-comment 端末一覧が届く前と、取得を始める前・取得の最中は取得中とする。一覧の取得失敗だけでは端末の失敗としない。
function remoteState(host, engine) {
  if (!host) return "ready";
  const entry = remoteEntries.get(host);
  if (!entry) return hostListFailed ? "unknown" : "loading";
  if (entry.pending || !entry.generation) return "loading";
  const value = entry.values[engine];
  return entry.failed.has(engine) || !(value && value.end > Date.now()) ? "failed" : "ready";
}

function remoteAccount(host, engine) {
  if (!host) return budgets[engine]?.account || "";
  return remoteEntries.get(host)?.accounts?.[engine] || "";
}

// pyfltr: allow-comment 端末の状態文は、その端末の値が並ぶ製品の枠の中に出す。端末全体の状態は両方の製品の枠に、取得できない製品が分かる文はその製品の枠にだけ出す。
function makeRemoteEntry(host) {
  const statuses = {};
  for (const engine of Object.keys(engines)) {
    const status = document.createElement("p");
    status.className = "secondary-text payg-remote-status";
    status.setAttribute("role", "status");
    status.dataset.paygHost = host;
    view.querySelector(`[data-payg-engine="${engine}"] .payg-remote-statuses`).append(status);
    statuses[engine] = status;
  }
  return {host, statuses, values: {}, accounts: {}, pending: false, generation: 0, failed: new Set(), legacy: false, error: ""};
}

function renderRemoteStatus(entry, now = Date.now()) {
  const current = Object.values(entry.values).some(value => value.end > now);
  const failed = Object.keys(engines).some(engine => entry.failed.has(engine));
  const action = entry.legacy ? "SSH先のatkを更新してください。" : "再取得を試してください。";
  const reason = entry.error ? `${entry.error} ` : "";
  for (const [engine, status] of Object.entries(entry.statuses)) {
    let text = "";
    if (entry.pending) {
      // pyfltr: allow-comment 値の無い端末は製品の区画に「取得中」の行を出す。古い週の値だけの端末は行を出さないため、状態の文で示す。
      text = !current && Object.keys(entry.values).length ? `${entry.host}の従量課金を取得中` : "";
    } else if (entry.failed.has(engine)) {
      text = `${entry.host}の従量課金の額を取得できません。${reason}${action}`;
    } else if (entry.generation && !failed && !current) {
      text = `${entry.host}の今週の値がありません。`;
    }
    status.textContent = text;
  }
}

function acceptRemote(entry, data, products, quiet = false) {
  const at = Date.parse(data?.fetched_at);
  for (const engine of products) {
    const budget = data?.payg_budget?.[engine];
    if (typeof budget?.account === "string") entry.accounts[engine] = budget.account;
    const weekStart = Date.parse(budget?.week_start);
    if (Number.isFinite(at) && Number.isFinite(weekStart) && Number.isFinite(budget.used_usd) &&
        (budget.unlimited === true || Number.isFinite(budget.budget_usd))) {
      entry.values[engine] = {budget, at, end: weekStart + 7 * 86400_000};
      entry.failed.delete(engine);
    } else if (!quiet || entry.failed.has(engine) || !recentlyObserved(entry.values[engine]?.at)) {
      entry.failed.add(engine);
    }
  }
}

async function updateRemote(host, entry, manual) {
  if (savingHosts.has(host) || entry.pending) return;
  const generation = ++entry.generation;
  entry.pending = true;
  renderPayg();
  let data;
  let failure;
  try {
    data = await readWithRetries(() => readBudgetSettings(host, {retry: true}), {
      manual, retryable: error => !(error instanceof LegacySettingsError),
    });
  } catch (error) {
    failure = error;
  }
  if (entry.generation !== generation) return;
  entry.pending = false;
  entry.legacy = failure instanceof LegacySettingsError;
  entry.error = entry.legacy ? "" : failure?.message ?? "";
  acceptRemote(entry, data, Object.keys(engines), !manual && !entry.legacy);
  renderPayg();
}

export function updateRemotePaygHosts(hosts, {refresh = false, manual = false} = {}) {
  if (!refresh && activeHostListReceived) return;
  if (hosts === null) {
    hostListFailed = true;
    renderPayg();
    remoteHostStatus.textContent = "登録済み端末を取得できません。再取得を試してください。";
    return;
  }
  if (!Array.isArray(hosts)) return;
  if (refresh) activeHostListReceived = true;
  hostListFailed = false;
  remoteHostStatus.textContent = "";
  const names = orderedHosts(hosts).slice(1);
  for (const [host, entry] of remoteEntries) {
    if (!names.includes(host)) {
      entry.generation++;
      for (const status of Object.values(entry.statuses)) status.remove();
      remoteEntries.delete(host);
    }
  }
  for (const [index, host] of names.entries()) {
    const entry = remoteEntries.get(host) ?? makeRemoteEntry(host);
    remoteEntries.delete(host);
    remoteEntries.set(host, entry);
    for (const status of Object.values(entry.statuses)) {
      const parent = status.parentElement;
      if (parent.children[index] !== status) parent.insertBefore(status, parent.children[index] ?? null);
    }
  }
  renderPayg();
  if (refresh && !document.hidden) {
    for (const [host, entry] of remoteEntries) void updateRemote(host, entry, manual);
  }
}

async function refreshRemotePaygHosts(manual) {
  const generation = ++remoteHostsGeneration;
  let hosts;
  try {
    ({hosts} = await readWithRetries(() => read("/api/usage/payg-hosts"), {manual}));
  } catch {
    hosts = null;
  }
  if (hosts !== null) hostListTime = Date.now();
  // pyfltr: allow-comment 端末の一覧を最近取得できていれば、自動更新の失敗では知らせず、その一覧のまま各端末の値を更新する。
  else if (!manual && recentlyObserved(hostListTime)) hosts = [...remoteEntries.keys()];
  if (generation === remoteHostsGeneration) updateRemotePaygHosts(hosts, {refresh: true, manual});
}

export function renderPayg() {
  const now = Date.now();
  for (const entry of remoteEntries.values()) renderRemoteStatus(entry, now);
  const notices = [];
  for (const engine of Object.keys(engines)) {
    const rows = view.querySelector(`[data-payg-engine="${engine}"] .payg-host-rows`);
    const budget = budgets[engine];
    const expired = budget?.resets_at && Date.parse(budget.resets_at) <= now;
    if (budgetFailures.has(engine)) notices.push(engines[engine]);
    const members = [];
    if (budgetLoading || (budget && !expired)) {
      members.push(expired ? {host: ""} : {host: "", budget, end: weekEnd(budget), observed: budgetObservedAt[engine]});
    }
    for (const entry of remoteEntries.values()) {
      const value = entry.values[engine];
      const current = value && value.end > now;
      // pyfltr: allow-comment 値の無い端末は空の行を出さず、失敗は状態の文だけで示す。
      if (current) {
        members.push({
          host: entry.host, budget: value.budget, stale: entry.failed.has(engine), at: value.at, end: value.end / 1000, observed: value.at / 1000,
        });
      }
      else if (entry.pending && !Object.keys(entry.values).length) members.push({host: entry.host});
    }
    rows.replaceChildren(...accountRows(engine, members));
  }
  budgetStatus.textContent = notices.length ? `${SERVE_HOST}の従量課金の額を取得できません（${notices.join("・")}）。再取得を試してください。` : "";
}

export function usePaygSnapshot(snapshot, requestedAt) {
  if (!snapshot) return;
  for (const engine of Object.keys(engines)) {
    if (!budgets[engine] && snapshot.budgets?.[engine] && Number.isFinite(snapshot.budget_observed_at?.[engine])) {
      budgets[engine] = snapshot.budgets[engine];
      budgetObservedAt[engine] = snapshot.budget_observed_at[engine];
    }
  }
  if (!budgetGeneration) budgetFailures = new Set(snapshot.budget_failures ?? []);
  if (rate === undefined && snapshot.rate) setRate(rateWithExpiry(snapshot.rate, snapshot.rate_ttl, requestedAt));
  renderPayg();
}

function budgetFailed(engine, manual) {
  if (manual || !recentlyObserved(budgetTimes[engine])) budgetFailures.add(engine);
}

async function updateBudget(manual) {
  const generation = ++budgetGeneration;
  budgetLoading = true;
  renderPayg();
  try {
    const result = await readWithRetries(() => read("/api/usage/payg-budget"), {manual});
    if (generation !== budgetGeneration) return;
    budgetFailures = new Set();
    for (const engine of Object.keys(engines)) {
      if (result[engine] && Object.keys(result[engine]).length) {
        budgets[engine] = result[engine];
        budgetTimes[engine] = Date.now();
        budgetObservedAt[engine] = budgetTimes[engine] / 1000;
      } else {
        budgetFailed(engine, manual);
      }
    }
  } catch {
    if (generation !== budgetGeneration) return;
    for (const engine of Object.keys(engines)) budgetFailed(engine, manual);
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

export function updatePayg({manual = false} = {}) {
  void refreshRemotePaygHosts(manual);
  return Promise.all([updateBudget(manual), updateRate()]);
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
      for (const host of orderedHosts(data.hosts).slice(1)) addHost(state, host);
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
    renderPayg();
  }
  if (readBack) editorStatus(row, "保存しました。");
  if (!row.host) void updateBudget(true);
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
