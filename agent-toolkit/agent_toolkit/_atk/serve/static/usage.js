import {contentShown, orderedHosts, textWithIdentifiers, loadingState, setBusy, BASE_PATH, SERVE_HOST, recentlyObserved, hurryReads, recoverRead} from "./common.js";
import {sendWhenConnected} from "./connection_recovery.js";
import {createCurrentRead} from "./current_read.js";
import {keptResponse} from "./kept_reads.js";
import {holdFocus} from "./focus_keeper.js";
import {registerScreen} from "./shell.js";
import {appendForecast, DAY, displayTimeFromSeconds, element, forecast, percent, quotaName, quotaRowTitle, quotaScope, meterRow, resetTime, rowHead, values, warned, windowTrack} from "./usage_display.js";
import {renderPayg, usePaygSnapshot, updateRemotePaygHosts} from "./usage_payg.js";

const view = document.getElementById("usage-content");
const refreshButton = document.getElementById("usage-refresh");
const antigravity = document.getElementById("usage-antigravity");
const antigravityLoading = document.getElementById("usage-antigravity-loading");
const antigravityWindows = document.getElementById("usage-antigravity-windows");
const providerNames = {claude: "Claude", codex: "Codex"};
const providers = Object.keys(providerNames);
const localQuotas = [
  {engine: "Claude", name: "Claude", command: "claude"},
  {engine: "Codex", name: "Codex", command: "codex"},
  {engine: "agy", name: "Antigravity", command: "agy"},
];
const SAME_WINDOW = 600;
let timer;
let data;

function link(text, href) {
  const node = element("a", text);
  node.href = href;
  node.target = "_blank";
  node.rel = "noopener noreferrer";
  return node;
}

function settleWindow(window, now) {
  return Number.isFinite(window.resets_at) && window.resets_at <= now ? null : window;
}

function measuredAt(window) {
  return window.usage_observed_at ?? window.observed_at ?? -Infinity;
}

// 途中のリセットは、その時に観測していた端末だけが知っている。
// pyfltr: allow-comment(判断の理由)
function latestStart(windows, reset) {
  const starts = windows.filter(window => Number.isFinite(window.started_at) && Math.abs(window.resets_at - reset) <= SAME_WINDOW)
    .map(window => window.started_at);
  return starts.length ? {started_at: Math.max(...starts)} : {};
}

function mergedWindow(windows) {
  const newest = windows.reduce((kept, window) => (window.observed_at ?? -Infinity) > (kept.observed_at ?? -Infinity) ? window : kept);
  const latest = {...newest, ...latestStart(windows, newest.resets_at)};
  if (latest.engine !== "claude" || !Number.isFinite(latest.resets_at)) return latest;
  const readings = windows.filter(window => Number.isFinite(window.used_percent) && window.resets_at === latest.resets_at);
  if (!readings.length) return latest;
  const reading = readings.reduce((kept, window) => measuredAt(window) > measuredAt(kept) ? window : kept);
  return {...latest, used_percent: reading.used_percent, usage_observed_at: measuredAt(reading), forecast: reading.forecast};
}

function nextReset(seconds, now) {
  return Number.isFinite(seconds) && seconds > now ? resetTime(seconds, now) : "不明";
}

function quota(window, now, id, prediction, sharedPeriod) {
  const row = meterRow();
  const title = quotaName(window);
  const rowTitle = quotaRowTitle(window, sharedPeriod);
  const heading = element("h5", rowTitle);
  heading.setAttribute('aria-label', sharedPeriod ? rowTitle : title);
  heading.id = id;
  heading.tabIndex = -1;
  const fraction = window.used_percent;
  const measured = Number.isFinite(fraction);
  const percentText = measured ? percent.format(fraction / 100) : window.engine === "claude" ? "不明" : "";
  row.append(rowHead(heading, percentText));
  windowTrack(row, sharedPeriod ? rowTitle : title, measured ? fraction : null, window, now, warned(prediction));
  if (Number.isFinite(window.duration_seconds) || Number.isFinite(window.resets_at)) {
    values(row, [["次回リセット", nextReset(window.resets_at, now)]]);
  }
  appendForecast(row, id, prediction, measured);
  return row;
}

function quotaGroup() {
  const group = element("section", "", "metric-quota-group ui-stack");
  group.dataset.density = "flush";
  return group;
}

function headQuotaGroup(group, name) {
  for (const row of group.children) row.classList.add("ui-nested");
  group.prepend(element("h4", name));
}

const remoteUsage = new Map();
let remoteHostList = [];

function hostName(host) {
  return host || SERVE_HOST;
}

function refreshFailure(usage, engine) {
  return usage.refresh_failures?.find(message => message.startsWith(providerNames[engine] + ":"));
}

function observedRecently(usage, engine) {
  const times = (usage?.windows ?? []).filter(window => window.engine === engine).map(window => window.observed_at ?? -Infinity);
  return times.length > 0 && recentlyObserved(Math.max(...times) * 1000);
}

function quietFailure(usage) {
  const reported = usage?.refresh_failures?.length ? providers.filter(engine => refreshFailure(usage, engine)) : [];
  if (usage?.antigravity && usage.refresh_failures?.some(message => message.startsWith("agy:"))) {
    if (!recentlyObserved(usage.antigravity.observed_at * 1000)) return false;
    if (!reported.length) return true;
  }
  const engines = reported.length ? reported : providers.filter(engine => usage?.windows?.some(window => window.engine === engine));
  return engines.length > 0 && engines.every(engine => quietEngine(usage, engine));
}

function quietEngine(usage, engine) {
  return observedRecently(usage, engine) && !refreshFailure(usage, engine)?.includes("認証");
}

function hostEntries(payload, reportFailure) {
  const localFailed = engine => reportFailure &&
    (Boolean(refreshFailure(payload, engine)) || !payload.refresh_failures?.length);
  const entries = [{host: "", usage: payload, failed: localFailed}];
  for (const host of remoteHostList) {
    const state = remoteUsage.get(host) ?? {pending: true};
    const failure = engine => state.usage && !state.usage.legacy && (state.manual || !quietEngine(state.usage, engine)) ?
      refreshFailure(state.usage, engine) : "";
    const error = state.manual || !quietFailure(state.usage) ? state.error : undefined;
    entries.push({host, usage: state.usage, error, pending: state.pending, failure});
  }
  return entries;
}

let lastReportFailure = false;
function latestReportFetch(members) {
  return members.map(member => member.usage.report_fetch)
    .filter(fetch => Number.isFinite(fetch?.at) && Array.isArray(fetch.windows))
    .reduce((latest, fetch) => !latest || fetch.at > latest.at ? fetch : latest, null);
}

function render(payload, reportFailure = lastReportFailure) {
  lastReportFailure = reportFailure;
  const now = Date.now() / 1000;
  const url = {
    claude: "https://claude.ai/settings/usage?from=cc_cli_limit_message",
    codex: "https://chatgpt.com/settings/usage?tab=overview",
  };
  const body = document.createDocumentFragment();
  const entries = hostEntries(payload, reportFailure);
  const notices = element("div", "", "usage-host-notices ui-stack ui-nested");
  notices.dataset.density = "compact";
  for (const entry of entries) {
    if (entry.error) notices.append(element("p", `${hostName(entry.host)}の利用枠を取得できません。${entry.error}`, "secondary-text"));
    if (entry.usage?.legacy) {
      const latest = (entry.usage.windows ?? []).reduce((stamp, window) =>
        Number.isFinite(window.observed_at) ? Math.max(stamp, window.observed_at) : stamp, -Infinity);
      const observed = Number.isFinite(latest) ? `最後の観測: ${displayTimeFromSeconds(latest)}` : "";
      const notice = element("p", "", "secondary-text");
      notice.append(...textWithIdentifiers(`${hostName(entry.host)}: SSH先のatkを更新してください。${observed}`));
      notices.append(notice);
    }
  }
  if (notices.childElementCount) body.append(notices);
  const showLinks = entries.some(entry => entry.usage);
  const links = document.getElementById("usage-official-links");
  if (!links.childElementCount) {
    links.append(...providers.map(engine => link(providerNames[engine] + "公式", url[engine])));
  }
  links.hidden = !showLinks;
  for (const engine of providers) {
    const name = providerNames[engine];
    const sections = new Map();
    for (const entry of entries) {
      if (!entry.usage) {
        if (entry.pending) sections.set(`host:${entry.host}`, [{...entry, usage: {windows: []}}]);
        continue;
      }
      const account = entry.usage.accounts?.[engine]?.key;
      const key = account ? `account:${account}` : `host:${entry.host}`;
      if (!sections.has(key)) sections.set(key, []);
      sections.get(key).push(entry);
    }
    const headings = new Map();
    for (const members of sections.values()) {
      const hosts = members.map(member => hostName(member.host));
      const own = members.some(member => !member.host);
      const suffix = own ? "" : `-${encodeURIComponent(members[0].host)}`;
      const section = element("section", "", "metric-section ui-panel ui-stack");
      section.dataset.plain = "";
      const provider = element("header", "", "metric-provider ui-split");
      const heading = element("h3", name, "section-heading");
      heading.id = `usage-${engine}${suffix}`;
      heading.tabIndex = -1;
      section.setAttribute("aria-labelledby", heading.id);
      provider.append(heading);
      section.append(provider);
      if (members[0].pending) {
        section.setAttribute("aria-busy", "true");
        section.append(loadingState(`${name}の利用枠を取得中`));
        headings.set(heading, hosts);
        body.append(section);
        continue;
      }
      for (const member of members) {
        const failure = member.failure?.(engine);
        if (failure || member.failed?.(engine)) {
          section.append(element("p", `${hostName(member.host)}の利用枠を取得できません。${failure ?? ""}`, "secondary-text"));
        }
      }

      const boundary = engine === "claude" ? latestReportFetch(members) : null;
      const reported = new Set((boundary?.windows ?? []).map(key => JSON.stringify(key)));
      const merged = new Map();
      for (const member of members) {
        for (const window of member.usage.windows ?? []) {
          if (window.engine !== engine) continue;
          if (boundary && (window.observed_at ?? -Infinity) < boundary.at && !reported.has(JSON.stringify([window.window_id, window.scope]))) {
            continue;
          }
          const settled = settleWindow(window, now);
          if (!settled) continue;
          const windowKey = JSON.stringify([settled.window_id, settled.scope]);
          merged.set(windowKey, [...(merged.get(windowKey) ?? []), settled]);
        }
      }
      const rows = [...merged.values()].map(mergedWindow);
      const groups = new Map();
      const periods = new Map();
      const periodKey = window => JSON.stringify([quotaScope(window), window.duration_seconds]);
      for (const window of rows) {
        if (window.window_id === "seven_day_overage_included") continue;
        const key = periodKey(window);
        periods.set(key, (periods.get(key) ?? 0) + 1);
      }
      for (const window of rows) {
        const scope = quotaScope(window);
        if (!groups.has(scope)) {
          const group = quotaGroup();
          if (groups.size) group.classList.add("ui-divided");
          groups.set(scope, group);
          section.append(group);
        }
        const id = `usage-${engine}${suffix}-quota-${encodeURIComponent(JSON.stringify([window.window_id, window.scope]))}`;
        const prediction = forecast(window, now);
        groups.get(scope).append(quota(window, now, id, prediction, periods.get(periodKey(window)) > 1));
      }
      if (groups.size > 1) {
        for (const [scope, group] of groups) headQuotaGroup(group, scope);
      }
      const available = members.map(member => member.usage.metadata?.[engine]?.reset_available_count)
        .find(count => count != null);
      if (engine === "codex" && available != null) {
        const recovery = element("div", "", "metric-recovery ui-stack");
        recovery.dataset.density = "compact";
        const recoveryHeading = element("h4", "リセット権", "section-heading");
        recoveryHeading.id = `usage-${engine}${suffix}-recovery`;
        recoveryHeading.tabIndex = -1;
        recovery.append(recoveryHeading);
        values(recovery, [["在庫", `${available}回`]]);
        section.append(recovery);
      }
      if (section.childElementCount === 1 && engine === "claude" && members.some(member => !member.host)) {
        section.append(element("p", "利用枠をまだ観測していません。", "empty-state"));
      }
      if (section.childElementCount > 1) {
        headings.set(heading, hosts);
        body.append(section);
      }
    }
    if (headings.size > 1) {
      for (const [heading, hosts] of headings) heading.append(`（${hosts.join("・")}）`);
    }
  }
  const restoreFocus = holdFocus(view, {fallback: () => refreshButton});
  const existing = new Map([...view.children].filter(child => child !== antigravity)
    .map(child => [child.getAttribute("aria-labelledby") || child.querySelector("h3")?.textContent || child.className, child]));
  let cursor = view.firstElementChild;
  for (const next of [...body.children]) {
    const key = next.getAttribute("aria-labelledby") || next.querySelector("h3")?.textContent || next.className;
    const saved = existing.get(key);
    existing.delete(key);
    const node = saved?.isEqualNode(next) ? saved : next;
    if (node !== cursor) view.insertBefore(node, cursor);
    if (saved && saved !== node) saved.remove();
    cursor = node.nextElementSibling;
  }
  for (const child of existing.values()) child.remove();
  restoreFocus();
}

async function request(path, {body, kept, prompt} = {}) {
  const url = BASE_PATH + path;
  const response = await (kept ? keptResponse(url) : body ? sendWhenConnected((resumed, transportHeaders) => fetch(url, {
    method: "POST", headers: {"Content-Type": "application/json", ...transportHeaders}, body: JSON.stringify(body),
    signal: AbortSignal.any([AbortSignal.timeout(90_000), resumed]),
  }), undefined, "usage") : recoverRead("usage", url, {prompt}, 90_000));
  const result = await response.json();
  if (!response.ok) throw new Error([result.error, result.next_action].filter(Boolean).join(" "));
  return result;
}

let usageBusy = {reading: false, options: null, queued: null};
const usageRead = createCurrentRead({
  screen: "usage", key: "refresh", message: error => error.quota ?? "利用枠を取得できません。", target: "usage", kept: true,
  read: async (_target, {options, kept}) => {
    // 前回の換算の率は、いつまで使えるか分からないため使わない。 pyfltr: allow-comment(判断の理由)
    if (kept) return {next: {...await request("/api/usage", {kept}), refreshing: false, antigravity_refreshing: false, earlier: true}, requestedAt: -Infinity};
    const requestedAt = Date.now();
    const next = options.force ? await request("/api/usage/refresh", {body: {force: true}}) :
      await request("/api/usage", {prompt: options.prompt});
    return {next, requestedAt};
  },
  show: ({next, requestedAt}, {kept}) => {
    contentShown("usage", {kept});
    remoteHostList = orderedHosts(next.payg_remote_hosts).slice(1);
    const earlier = new Map(remoteUsage);
    remoteUsage.clear();
    // `atk serve`の再起動の後は、別のホストの分が届くまで前の内容を残す。 pyfltr: allow-comment(判断の理由)
    for (const [host, sample] of Object.entries(next.remote_usage ?? {})) {
      remoteUsage.set(host, sample.pending ? earlier.get(host) ?? sample : sample);
    }
    updateRemotePaygHosts(next.payg_remote_hosts, next.remote_budgets);
    usePaygSnapshot(next.payg_snapshot, requestedAt);
    renderAntigravity(next.antigravity ?? {windows: []});
    data = next;
    render(data, reportsFailure(data));
    if (kept) renderBusy();
  },
  problem: ({next}) => reportsFailure(next) ? quotaFailure(next) : null,
  // 失敗の帯が出ると見出しの再取得は隠れるため、そこにあった操作位置を帯の再取得へ移す。
  // pyfltr: allow-comment(判断の理由)
  beforeNotice: () => {
    const pressed = document.activeElement === refreshButton;
    return () => { if (pressed) document.querySelector("#update-status button").focus(); };
  },
  retryManually: retryFromNotice,
  onBusy: state => {
    usageBusy = state;
    renderBusy();
  },
});

function renderBusy() {
  renderRefreshButton();
  document.getElementById("usage-loading").hidden = !usageBusy.reading || Boolean(data);
  antigravityLoading.hidden = usageBusy.reading ? antigravityLoading.hidden : !data?.antigravity_refreshing;
}

function reportsFailure(usage) {
  return Boolean(usage.refresh_failures?.length) && (usage.manual || !quietFailure(usage));
}

function quotaFailure({refresh_failures: failures, windows = [], antigravity}) {
  const failed = failures.map(message => localQuotas.find(({engine}) => message.startsWith(`${engine}:`)));
  const unknown = failed.includes(undefined);
  const quotas = localQuotas.filter(quota => failed.includes(quota));
  const engines = new Set(windows.map(window => window.engine));
  if (antigravity?.windows.length) engines.add("agy");
  const shown = unknown ? engines.size > 0 : quotas.some(quota => engines.has(quota.engine.toLowerCase()));
  const error = Object.assign(new Error("利用枠を取得できません。"), {shown});
  if (unknown) return error;
  const commands = quotas.map(quota => `「${quota.command}」`).join("");
  return Object.assign(error, {
    quota: `${quotas.map(quota => quota.name).join("・")}の利用枠を取得できません。`,
    check: `${SERVE_HOST}で${commands}を起動し、利用枠を表示できるか確かめてください。`,
  });
}

function update(force) {
  return usageRead.refresh(force ? {force} : {});
}

function renderAntigravity(result) {
  const now = Date.now() / 1000;
  const groups = new Map();
  for (const window of result.windows) {
    if (!groups.has(window.group)) groups.set(window.group, []);
    groups.get(window.group).push(window);
  }
  const content = element("div");
  const isWeekly = window => /^(?:Weekly Remaining|Weekly Limit Remaining)$/.test(window.name);
  for (const [name, windows] of groups) {
    const group = quotaGroup();
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", name);
    const titles = new Map();
    for (const window of windows.slice().sort((left, right) => Number(isWeekly(right)) - Number(isWeekly(left)))) {
      const row = meterRow();
      const duration = isWeekly(window) ? 7 * DAY : /^Five Hour(?: Limit)? Remaining$/.test(window.name) ? 5 * 3600 : undefined;
      const title = duration === 7 * DAY ? "週" : duration === 5 * 3600 ? "5時間" : window.name;
      const ordinal = (titles.get(window.name) ?? 0) + 1;
      titles.set(window.name, ordinal);
      const id = `usage-antigravity-${encodeURIComponent(JSON.stringify([name, window.name, ordinal]))}`;
      const heading = element("h5", title);
      heading.id = id;
      heading.tabIndex = -1;
      const expired = Number.isFinite(window.resets_at) && window.resets_at <= now;
      const showRemaining = Number.isFinite(window.remaining_fraction) && !expired;
      const used = showRemaining ? 100 * (1 - window.remaining_fraction) : null;
      const reading = {used_percent: used, resets_at: window.resets_at, started_at: window.started_at, duration_seconds: duration,
        observed_at: result.observed_at};
      const prediction = duration && showRemaining ? forecast(reading, now) : {kind: "missing"};
      row.append(rowHead(heading, showRemaining ? percent.format(used / 100) : ""));
      windowTrack(row, `${name}・${title}`, used, reading, now, warned(prediction));
      if (duration || (!expired && Number.isFinite(window.resets_at))) values(row, [["次回リセット", nextReset(window.resets_at, now)]]);
      appendForecast(row, id, prediction, showRemaining);
      group.append(row);
    }
    if (groups.size > 1) headQuotaGroup(group, name);
    if (content.childElementCount) group.classList.add("ui-divided");
    content.append(group);
  }
  const shown = antigravityWindows.children;
  if (shown.length === content.childElementCount && [...shown].every((node, index) => node.isEqualNode(content.children[index]))) return;
  const restoreFocus = holdFocus(antigravityWindows, {fallback: () => refreshButton});
  antigravityWindows.replaceChildren(...content.children);
  antigravity.hidden = !groups.size;
  restoreFocus();
}

function retryFromNotice() {
  if (refreshRequested()) return usageRead.settled();
  if (!data?.refreshing) return refreshProviders();
  hurryReads("usage");
  return usageRead.refresh({prompt: true});
}

function refreshRequested() {
  return Boolean(usageBusy.options?.force || usageBusy.queued?.force);
}

function renderRefreshButton() {
  setBusy(refreshButton, (usageBusy.reading && (!data || data.earlier)) || refreshRequested() || Boolean(data?.refreshing));
}

function refreshProviders() {
  if (refreshRequested() || data?.refreshing) return undefined;
  hurryReads("usage");
  return update(true);
}

function visibility() {
  clearInterval(timer);
  if (document.hidden) return;
  void update(false);
  timer = setInterval(() => void update(false), 300_000);
}

registerScreen("usage", {init: () => {
  renderPayg();
  let scheduled = false;
  document.addEventListener("atk-observation", ({detail}) => {
    if (scheduled || document.hidden || !["resync", "hosts", "local-usage", "usage", "settings", "budget", "antigravity", "rate"].includes(detail.kind)) return;
    scheduled = true;
    requestAnimationFrame(() => {
      scheduled = false;
      void update(false);
    });
  });
  refreshButton.addEventListener("click", refreshProviders);
  document.addEventListener("visibilitychange", visibility);
  document.addEventListener("atk-screen-change", event => {
    if (event.detail === "usage") renderPayg();
  });
  visibility();
}});
