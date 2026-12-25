import {recentlyObserved, orderedHosts, SERVE_HOST, formatDisplayTime, formatUsd, textWithIdentifiers} from "./common.js";
import {hostLabel} from "./settings_parts.js";
import {DAY, appendForecast, element, forecast, meterRow, percent, resetTime, rowHead, values, warned, windowTrack} from "./usage_display.js";

const engines = {claude: "Claude", codex: "Codex", gemini: "Gemini"};
const currencies = {
  jpy: new Intl.NumberFormat("ja-JP", {style: "currency", currency: "JPY", maximumFractionDigits: 0}),
};
const view = document.getElementById("usage-payg");
const budgetStatus = document.getElementById("usage-payg-budget-status");
const remoteHostStatus = document.getElementById("usage-payg-remote-host-status");
const remoteEntries = new Map();
let hostListFailed = false;
let rate;
let rateExpiry;
const budgets = {};
const budgetObservedAt = {};
let budgetFailures = new Set();
let budgetLoading = true;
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

function unknownSpend(budget) {
  return budget.usage_state === "unknown" || (budget.used_usd === 0 && !["zero", "positive"].includes(budget.usage_state));
}

function hostRow(id, hosts, budget, waiting, account = "", timing = {}) {
  const row = meterRow("payg-host-row");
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
  const unknown = unknownSpend(budget);
  const limited = !unknown && budget.unlimited !== true && limit > 0;
  const ratio = limited ? budget.used_usd / limit : NaN;
  const ceiling = Number.isFinite(limit) && limit > 0 ?
    (unknown ? "USD " : "") + (limit < 0.5 ? "1未満" : Math.round(limit)) : budget.unlimited === true ? "無制限" : "無効";
  row.append(rowHead(heading, limited ? percent.format(ratio) : ""));
  const tiny = budget.used_usd < 0.5 && (budget.used_usd > 0 || budget.usage_state === "positive");
  const oldZero = budget.used_usd === 0 && (timing.old || !recentlyObserved(timing.observed * 1000));
  const spend = unknown ? "不明" : tiny ? "USD 1未満" : oldZero ? "最終取得時 USD 0" : formatUsd(budget.used_usd, {whole: true});
  reading.textContent = `${spend} / ${ceiling}`;
  row.append(reading);
  if (budget.reason) row.append(note(budget.reason));
  const prediction = limited ?
    forecast({used_percent: 100 * ratio, resets_at: timing.end, duration_seconds: 7 * DAY, observed_at: timing.observed}, now) :
    {kind: "missing"};
  const duration = Number.isFinite(end) ? 7 * DAY : undefined;
  windowTrack(row, `${heading.textContent}の週予算`, limited ? Math.min(100, 100 * ratio) : null, {duration_seconds: duration, resets_at: end}, now, warned(prediction));
  if (Number.isFinite(end)) values(row, [["次回リセット", resetTime(end, now)]]);
  appendForecast(row, id, prediction, limited);
  const yen = budget.used_usd * currentRate()?.jpy_per_usd;
  if (!unknown && Number.isFinite(yen) && (!tiny || Math.round(yen) > 0)) {
    reading.tabIndex = 0;
    reading.dataset.tooltip = `使用額の目安 約${currencies.jpy.format(yen)}`;
    reading.setAttribute("aria-description", reading.dataset.tooltip);
  }
  return row;
}

function limitOf(budget) {
  return budget.unlimited === true || !Number.isFinite(budget.budget_usd) ? Infinity : budget.budget_usd;
}

function sharedBudget(members) {
  const used = members.reduce((total, member) => total + (member.budget.own_used_usd ?? member.budget.used_usd), 0);
  const limit = Math.min(...members.map(member => limitOf(member.budget)));
  const known = members.every(member => !unknownSpend(member.budget));
  const positive = used > 0 || members.some(member => member.budget.usage_state === "positive");
  return {used_usd: used, budget_usd: limit, unlimited: !Number.isFinite(limit), usage_state: !known ? "unknown" : positive ? "positive" : "zero"};
}

function sharedTiming(members) {
  const end = members.map(member => member.end).find(Number.isFinite);
  const observed = Math.max(...members.map(member => member.observed).filter(Number.isFinite));
  const old = members.some(member => !recentlyObserved(member.observed * 1000));
  return {end, old, observed: Number.isFinite(observed) ? observed : undefined};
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

function accountRows(engine, members) {
  const accountOf = member => member.budget?.account || remoteAccount(member.host, engine);
  const localAccount = budgets[engine]?.account;
  const byHost = new Map(members.map(member => [member.host, member]));
  if (localAccount && members.some(member => accountOf(member) === localAccount)) {
    for (const peer of budgets[engine].peers ?? []) {
      const member = byHost.get(peer.host);
      const stored = {
        budget: {...peer, account: localAccount}, staleAt: peer.fetched_at * 1000, end: weekEnd(budgets[engine]), observed: peer.fetched_at,
      };
      if (!member) byHost.set(peer.host, {host: peer.host, ...stored});
      else if (!member.weekMismatch && (!member.budget || (member.stale && member.at < stored.staleAt))) Object.assign(member, stored);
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
    if (group.every(({budget}) => budget?.key_configured === false ||
        (budget?.budget_usd === 0 && !budget.unlimited))) continue;
    if (group.length === 1) {
      const message = group[0].weekMismatch ? "週の起点が異なります。" : "取得中";
      shown.push(hostRow(rowId(), [group[0].host], group[0].budget, message, "", group[0]));
      continue;
    }
    for (const member of group) {
      if (member.stale && member.staleAt === undefined) member.staleAt = member.at;
      member.state = remoteState(member.host, engine);
    }
    const valued = group.filter(member => member.budget);
    const different = group.filter(member => member.weekMismatch);
    const waiting = group.filter(member => !member.weekMismatch && !member.budget && member.state !== "failed");
    const failed = group.filter(member => !member.weekMismatch && !member.budget && member.state === "failed");
    const missing = waiting.length ? "取得中" : failed.length ? "取得できません" : "週の起点が異なります。";
    const row = valued.length ?
      hostRow(rowId(), group.map(member => member.host), sharedBudget(valued), "", account, sharedTiming(valued)) :
      hostRow(rowId(), group.map(member => member.host), undefined, missing, account);
    for (const member of valued) {
      if (member.budget.reason) row.append(note(hostLabel(member.host) + ": " + member.budget.reason));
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
    if (valued.length && different.length) row.append(note(`${names(different)}は週の起点が異なるため、合計に含めていません。`));
    shown.push(row);
  }
  return shown;
}

function remoteState(host, engine) {
  if (!host) return "ready";
  const entry = remoteEntries.get(host);
  if (!entry) return hostListFailed ? "unknown" : "loading";
  if (entry.pending || !entry.received) return "loading";
  const value = entry.values[engine];
  return entry.failed.has(engine) || !(value && value.end > Date.now()) ? "failed" : "ready";
}

function remoteAccount(host, engine) {
  if (!host) return budgets[engine]?.account || "";
  return remoteEntries.get(host)?.accounts?.[engine] || "";
}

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
  return {host, statuses, values: {}, accounts: {}, pending: false, received: false, failed: new Set(), legacy: false, error: ""};
}

function renderRemoteStatus(entry, now = Date.now()) {
  const current = Object.values(entry.values).some(value => value.end > now);
  const failed = Object.keys(engines).some(engine => entry.failed.has(engine));
  const action = entry.legacy ? "SSH先のatkを更新してください。" : "再取得を試してください。";
  const reason = entry.error ? `${entry.error} ` : "";
  for (const [engine, status] of Object.entries(entry.statuses)) {
    let text = "";
    if (entry.pending) {
      text = !current && Object.keys(entry.values).length ? `${entry.host}の従量課金を取得中` : "";
    } else if (entry.failed.has(engine)) {
      text = `${entry.host}の従量課金の額を取得できません。${reason}${action}`;
    } else if (entry.received && !failed && !current && !entry.values[engine]?.weekMismatch) {
      text = `${entry.host}の今週の値がありません。`;
    }
    status.textContent = text;
  }
}

function acceptRemote(entry, data, products) {
  const at = Date.parse(data?.fetched_at);
  for (const engine of products) {
    let budget = data?.payg_budget?.[engine];
    if (engine === "gemini" && budget?.reason === "agyの記録に、使用量か単価を読めない応答があります。") {
      budget = {...budget, reason: ""};
    }
    if (typeof budget?.account === "string") entry.accounts[engine] = budget.account;
    const weekStart = Date.parse(budget?.week_start);
    if (Number.isFinite(at) && Number.isFinite(weekStart) && Number.isFinite(budget.used_usd) &&
        (budget.unlimited === true || Number.isFinite(budget.budget_usd))) {
      const sameWeek = !data.week_start || data.week_start === budget.week_start;
      const end = weekStart + 7 * DAY * 1000;
      entry.values[engine] = {budget, at, end: sameWeek ? end : 0, weekMismatch: !sameWeek && end > Date.now()};
      entry.failed.delete(engine);
    } else {
      entry.failed.add(engine);
    }
  }
}

export function updateRemotePaygHosts(hosts, snapshots) {
  if (hosts === null) {
    hostListFailed = true;
    renderPayg();
    if (remoteEntries.size) return;
    remoteHostStatus.textContent = "登録済み端末を取得できません。再取得を試してください。";
    return;
  }
  if (!Array.isArray(hosts)) return;
  hostListFailed = false;
  remoteHostStatus.textContent = "";
  const names = orderedHosts(hosts).slice(1);
  for (const [host, entry] of remoteEntries) {
    if (!names.includes(host)) {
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
  for (const [host, entry] of remoteEntries) {
    const sample = snapshots?.[host];
    entry.pending = !sample || sample.pending;
    if (entry.pending) continue;
    entry.received = true;
    entry.legacy = Boolean(sample.legacy);
    entry.error = entry.legacy ? "" : sample.error ?? "";
    acceptRemote(entry, sample, Object.keys(engines));
    if (sample.error) entry.failed = new Set(Object.keys(engines));
  }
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
      if (current) {
        members.push({
          host: entry.host, budget: value.budget, stale: entry.failed.has(engine), at: value.at, end: value.end / 1000, observed: value.at / 1000,
        });
      }
      else if (value?.weekMismatch && !entry.failed.has(engine)) {
        members.push({host: entry.host, weekMismatch: true});
      }
      else if (entry.pending && !Object.keys(entry.values).length) members.push({host: entry.host});
    }
    const updated = accountRows(engine, members);
    const section = rows.closest("[data-payg-engine]");
    section.hidden = !updated.length && !section.querySelector(".payg-remote-status:not(:empty)");
    for (const [index, row] of updated.entries()) {
      const previous = rows.children[index];
      if (!previous) rows.append(row);
      else if (!previous.isEqualNode(row)) previous.replaceWith(row);
    }
    while (rows.children.length > updated.length) rows.lastElementChild.remove();
  }
  view.hidden = !hostListFailed && !notices.length && !view.querySelector("[data-payg-engine]:not([hidden])");
  budgetStatus.textContent = notices.length ? `${SERVE_HOST}の従量課金の額を取得できません（${notices.join("・")}）。再取得を試してください。` : "";
}

export function usePaygSnapshot(snapshot, requestedAt) {
  budgetLoading = !snapshot?.budgets;
  if (snapshot?.budgets) {
    for (const engine of Object.keys(engines)) {
      budgets[engine] = snapshot.budgets[engine];
      budgetObservedAt[engine] = snapshot.budget_observed_at?.[engine];
    }
    budgetFailures = new Set(snapshot.budget_failures ?? []);
  }
  if (snapshot?.rate) setRate(rateWithExpiry(snapshot.rate, snapshot.rate_ttl, requestedAt));
  renderPayg();
}
