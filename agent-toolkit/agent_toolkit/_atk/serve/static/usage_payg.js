import {recentlyObserved, orderedHosts, SERVE_HOST, formatDisplayTime, formatUsd, textWithIdentifiers} from "./common.js";
import {hostLabel} from "./settings_parts.js";
import {DAY, appendForecast, element, forecast, percent, resetTime, rowHead, values, warned, windowTrack} from "./usage_display.js";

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
// pyfltr: allow-comment 自端末の使用額を観測した時刻（秒）。見込みの算出に使う。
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

function disabledAndUnused(budget) {
  return budget?.budget_usd === 0 && !budget.unlimited && budget.used_usd === 0;
}

// pyfltr: allow-comment 旧版の省略判定には鍵なしや未計測も含まれるため、丸め前の実績を確認できた応答だけを使う。
function omittable(engine, {host, budget, stale, staleAt, observed, end}) {
  return disabledAndUnused(budget) && budget.usage_state === "zero" && !budget.reason &&
    !stale && staleAt === undefined && recentlyObserved(observed * 1000) && end > Date.now() / 1000 &&
    (host ? remoteState(host, engine) === "ready" : !budgetLoading && !budgetFailures.has(engine));
}

function unknownSpend(budget) {
  return budget.usage_state === "unknown" || (budget.used_usd === 0 && !["zero", "positive"].includes(budget.usage_state));
}

// pyfltr: allow-comment 週の使用額と予算を、サブスクリプションの枠と同じ形式（使用率、週の目盛りと経過、次回リセット、見込み）で示す。
// pyfltr: allow-comment 判断に使う使用額と上限との比を先に置き、円の目安は金額のツールチップに示す。残額は2つの値から読めるため示さない。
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
  const end = !disabledAndUnused(budget) && Number.isFinite(timing.end) && timing.end > now ? timing.end : NaN;
  const limit = budget.budget_usd;
  const unknown = unknownSpend(budget);
  const limited = !unknown && budget.unlimited !== true && limit > 0;
  const ratio = limited ? budget.used_usd / limit : NaN;
  const ceiling = Number.isFinite(limit) && limit > 0 ?
    (unknown ? "USD " : "") + (limit < 0.5 ? "1未満" : Math.round(limit)) : budget.unlimited === true ? "無制限" : "無効";
  row.append(rowHead(heading, limited ? `使用率 ${percent.format(ratio)}` : ""));
  const tiny = budget.used_usd < 0.5 && (budget.used_usd > 0 || budget.usage_state === "positive");
  const oldZero = budget.used_usd === 0 && (timing.old || !recentlyObserved(timing.observed * 1000));
  const spend = unknown ? "不明" : tiny ? "USD 1未満" : oldZero ? "最終取得時 USD 0" : formatUsd(budget.used_usd, {whole: true});
  reading.textContent = `${spend} / ${ceiling}`;
  row.append(reading);
  if (budget.reason) row.append(note(budget.reason));
  const prediction = limited ?
    forecast({used_percent: 100 * ratio, resets_at: end, duration_seconds: 7 * DAY, observed_at: timing.observed}, now) :
    {kind: "missing"};
  // pyfltr: allow-comment 週の目盛りは期間が分かる行にだけ描く（週の長さを渡さなければ目盛りを描かない）。
  const duration = Number.isFinite(end) ? 7 * DAY : undefined;
  windowTrack(row, `${heading.textContent}の週予算`, limited ? Math.min(100, 100 * ratio) : null, duration, end, now, warned(prediction));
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

function settingText(budget) {
  return budget.unlimited === true ? "無制限" : budgetText(String(budget.budget_usd));
}

// pyfltr: allow-comment 予算判定と同じく、使用額は全端末の合計、上限は全端末の設定値の最小値で示す。
function sharedBudget(members) {
  const used = members.reduce((total, member) => total + (member.budget.own_used_usd ?? member.budget.used_usd), 0);
  const limit = Math.min(...members.map(member => limitOf(member.budget)));
  const known = members.every(member => !unknownSpend(member.budget));
  const positive = used > 0 || members.some(member => member.budget.usage_state === "positive");
  return {used_usd: used, budget_usd: limit, unlimited: !Number.isFinite(limit), usage_state: !known ? "unknown" : positive ? "positive" : "zero"};
}

// pyfltr: allow-comment 同じアカウントの端末は同じ週を数えるため、週の終わりは分かる端末の値を使い、観測時刻は最も新しい端末の時刻とする。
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
    if ((!account || (!hostListFailed && !budgetFailures.has(engine) &&
        [...remoteEntries.values()].every(entry => typeof entry.accounts[engine] === "string" || remoteState(entry.host, engine) === "ready"))) &&
        group.every(member => omittable(engine, member))) continue;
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
    if (valued.length && different.length) row.append(note(`${names(different)}は週の起点が異なるため、合計に含めていません。`));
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
    } else if (entry.generation && !failed && !current && !entry.values[engine]?.weekMismatch) {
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
  for (const [host, entry] of remoteEntries) {
    const sample = snapshots?.[host];
    entry.pending = !sample || sample.pending;
    if (entry.pending) continue;
    entry.generation++;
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
      // pyfltr: allow-comment 値の無い端末は空の行を出さず、失敗は状態の文だけで示す。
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
