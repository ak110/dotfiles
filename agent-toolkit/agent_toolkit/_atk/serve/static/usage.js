import {orderedHosts, textWithIdentifiers, recordUpdateSuccess, recentlyObserved, runUpdateRetry, setDisplayedReadError, BASE_PATH, SERVE_HOST} from "./common.js";
import {registerScreen} from "./shell.js";
import {appendForecast, DAY, displayTimeFromSeconds, element, forecast, percent, quotaName, quotaRowTitle, quotaScope, meterRow, resetTime, rowHead, values, warned, windowTrack} from "./usage_display.js";
import {renderPayg, usePaygSnapshot, updateRemotePaygHosts} from "./usage_payg.js";

const view = document.getElementById("usage-content");
const refreshButton = document.getElementById("usage-refresh");
const antigravity = document.getElementById("usage-antigravity");
const antigravityLoading = document.getElementById("usage-antigravity-loading");
const antigravityWindows = document.getElementById("usage-antigravity-windows");
let waitingForUpdate = false;
const providerNames = {claude: "Claude", codex: "Codex"};
const providers = Object.keys(providerNames);
let pending = false;
let timer;
let data;

function link(text, href) {
  const node = element("a", text);
  node.href = href;
  return node;
}

// pyfltr: allow-comment Claudeの全体週次枠は、サーバーが新規起動の保護と同じ直近の消費速度で求めた見込み（forecast）を使う。値を渡さない旧版の端末と他の枠は窓の開始からの平均で計算する。
function predictionFor(window, now) {
  if (Number.isFinite(window.resets_at) && window.resets_at <= now) return {kind: "expired"};
  const local = forecast(window, now);
  return window.forecast && (local.kind === "exhausted" || local.kind === "sufficient") ? window.forecast : local;
}

// pyfltr: allow-comment リセット予定を過ぎた枠は今の値を持たないため、行を出さない。
function settleWindow(window, now) {
  return Number.isFinite(window.resets_at) && window.resets_at <= now ? null : window;
}

function measuredAt(window) {
  return window.usage_observed_at ?? window.observed_at ?? -Infinity;
}

// pyfltr: allow-comment 端末をまたぐ統合では、行は最新の観測を採用し、Claudeの使用率は同じ枠（サーバーが分の境界にそろえたリセット時刻の一致）で最も新しく読み取った値を使う。
function mergedWindow(windows) {
  const latest = windows.reduce((kept, window) => (window.observed_at ?? -Infinity) > (kept.observed_at ?? -Infinity) ? window : kept);
  if (latest.engine !== "claude" || !Number.isFinite(latest.resets_at)) return latest;
  const readings = windows.filter(window => Number.isFinite(window.used_percent) && window.resets_at === latest.resets_at);
  if (!readings.length) return latest;
  const reading = readings.reduce((kept, window) => measuredAt(window) > measuredAt(kept) ? window : kept);
  return {...latest, used_percent: reading.used_percent, usage_observed_at: measuredAt(reading), forecast: reading.forecast};
}

// pyfltr: allow-comment 期間のある枠は時刻が分からなくても次回リセットの行を残し、過ぎた時刻は次回として示さない。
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
  const percentText = measured ? `使用率 ${percent.format(fraction / 100)}` : window.engine === "claude" ? "使用率 不明" : "";
  row.append(rowHead(heading, percentText));
  windowTrack(row, sharedPeriod ? rowTitle : title, measured ? fraction : null, window.duration_seconds, window.resets_at, now,
    warned(prediction));
  if (Number.isFinite(window.duration_seconds) || Number.isFinite(window.resets_at)) {
    values(row, [["次回リセット", nextReset(window.resets_at, now)]]);
  }
  appendForecast(row, id, prediction, measured);
  return row;
}

// pyfltr: allow-comment 同じ対象（全体・モデルなど）の枠の行のまとまり。行は自分の余白と区切りの線を持つため、間を空けずに積む。
function quotaGroup() {
  const group = element("section", "", "metric-quota-group ui-stack");
  group.dataset.density = "flush";
  return group;
}

// pyfltr: allow-comment 対象が複数ある時だけ見出しを付け、行を見出しの下の線で字下げして見出しとの対応を示す。
function headQuotaGroup(group, name) {
  for (const row of group.children) row.classList.add("ui-rail");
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

// pyfltr: allow-comment 失敗した製品の表示中の値が全て最近の観測なら、自動更新の失敗を知らせない。通信自体の失敗は、値を持つ製品を対象にする。
function quietFailure(usage) {
  const reported = usage?.refresh_failures?.length ? providers.filter(engine => refreshFailure(usage, engine)) : [];
  const engines = reported.length ? reported : providers.filter(engine => usage?.windows?.some(window => window.engine === engine));
  return engines.length > 0 && engines.every(engine => quietEngine(usage, engine));
}

// pyfltr: allow-comment 認証の失敗は待っても直らず、ユーザーの操作が要るため、値が新しくても知らせる。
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
// pyfltr: allow-comment 同じアカウントの全ホストのうち最新の完全取得を境界にし、それより前の観測でその取得に無い枠を除く。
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
  const notices = element("div", "", "usage-host-notices ui-stack");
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
  // pyfltr: allow-comment 公式の利用状況へのリンクは、画面上部の縦の領域を増やさないよう再取得ボタンと同じ行に置く。
  const links = document.getElementById("usage-official-links");
  if (!links.childElementCount) {
    links.append(...providers.map(engine => link(providerNames[engine] + "の公式の利用状況を開く", url[engine])));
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
      const provider = element("header", "", "metric-provider ui-split");
      const heading = element("h3", name, "section-heading");
      heading.id = `usage-${engine}${suffix}`;
      heading.tabIndex = -1;
      section.setAttribute("aria-labelledby", heading.id);
      provider.append(heading);
      section.append(provider);
      if (members[0].pending) {
        section.setAttribute("aria-busy", "true");
        section.append(element("p", "取得中…", "secondary-text"));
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
          groups.set(scope, group);
          section.append(group);
        }
        const id = `usage-${engine}${suffix}-quota-${encodeURIComponent(JSON.stringify([window.window_id, window.scope]))}`;
        const prediction = predictionFor(window, now);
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
      // pyfltr: allow-comment アカウントを確認できない端末は同じアカウントの端末とまとめられないため、別に示す理由を添える。
      const unidentified = section.childElementCount > 1 && !members[0].usage.accounts?.[engine]?.key;
      if (unidentified && entries.filter(entry => entry.usage).length > 1) {
        section.append(element("p", `${hosts.join("・")}の${name}のアカウントを確認できないため、他の端末とまとめていません。` +
          "アカウントの確認に失敗している場合は、その端末で利用枠を再取得してください。", "secondary-text"));
      } else if (unidentified) {
        section.append(element("p", "アカウントを識別できません。利用枠を再取得してください。", "secondary-text"));
      } else if (section.childElementCount === 1 && engine === "claude" && members.some(member => !member.host)) {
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
  const active = document.activeElement;
  let focusTarget;
  if (view.contains(active) && active.id) {
    focusTarget = [...body.querySelectorAll("[id]")].find(node => node.id === active.id);
  }
  if (!focusTarget && view.contains(active) && active.tagName === "A") {
    focusTarget = [...body.querySelectorAll("a")].find(link => link.href === active.href);
  }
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
  if (focusTarget?.isConnected) {
    focusTarget.focus({preventScroll: true});
  }
}

async function request(path, body) {
  const response = await fetch(BASE_PATH + path, {signal: AbortSignal.timeout(90_000), ...(body ? {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  } : {})});
  const result = await response.json();
  if (!response.ok) throw new Error([result.error, result.next_action].filter(Boolean).join(" "));
  return result;
}

async function update(force) {
  if (pending) {
    waitingForUpdate = true;
    return;
  }
  pending = true;
  if (!data) document.getElementById("usage-loading").hidden = false;
  renderRefreshButton();
  try {
    const requestedAt = Date.now();
    const next = force ? await request("/api/usage/refresh", {force: true}) : await request("/api/usage");
    remoteHostList = orderedHosts(next.payg_remote_hosts).slice(1);
    remoteUsage.clear();
    for (const [host, sample] of Object.entries(next.remote_usage ?? {})) remoteUsage.set(host, sample);
    updateRemotePaygHosts(next.payg_remote_hosts, next.remote_budgets);
    usePaygSnapshot(next.payg_snapshot, requestedAt);
    if (next.antigravity && JSON.stringify(next.antigravity) !== JSON.stringify(data?.antigravity)) {
      renderAntigravity(next.antigravity);
    }
    data = next;
    const failed = Boolean(data.refresh_failures?.length) && (data.manual || !quietFailure(data));
    render(data, failed);
    if (failed) {
      setDisplayedReadError("usage", "refresh", "利用枠を取得できません。", () => update(false), retryFromNotice);
    } else {
      recordUpdateSuccess("usage", "refresh");
    }
    refreshButton.toggleAttribute("data-concealed", failed && !data.refreshing);
  } catch {
    setDisplayedReadError("usage", "refresh", "利用枠を取得できません。", () => update(false), retryFromNotice);
  } finally {
    pending = false;
    renderRefreshButton();
    document.getElementById("usage-loading").hidden = true;
    antigravityLoading.hidden = !data?.antigravity_refreshing;
    if (waitingForUpdate) {
      waitingForUpdate = false;
      void update(false);
    }
  }
}

function renderAntigravity(result) {
  const now = Date.now() / 1000;
  const groups = new Map();
  for (const window of result.windows) {
    if (!groups.has(window.group)) groups.set(window.group, []);
    groups.get(window.group).push(window);
  }
  const content = document.createDocumentFragment();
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
      // pyfltr: allow-comment 期間の分かる枠だけを、ClaudeとCodexと同じ見込みの計算へ載せる。観測時刻は取得した時刻とする。
      const prediction = duration && showRemaining
        ? predictionFor({used_percent: used, resets_at: window.resets_at, duration_seconds: duration, observed_at: result.observed_at}, now)
        : {kind: "missing"};
      row.append(rowHead(heading, showRemaining ? `使用率 ${percent.format(used / 100)}` : ""));
      windowTrack(row, `${name}・${title}`, used, duration, window.resets_at, now, warned(prediction));
      if (duration || (!expired && Number.isFinite(window.resets_at))) values(row, [["次回リセット", nextReset(window.resets_at, now)]]);
      appendForecast(row, id, prediction, showRemaining);
      group.append(row);
    }
    if (groups.size > 1) headQuotaGroup(group, name);
    content.append(group);
  }
  const active = document.activeElement;
  const activeId = antigravityWindows.contains(active) ? active.id : "";
  antigravityWindows.replaceChildren(content);
  if (activeId) {
    const target = document.getElementById(activeId);
    target?.focus({preventScroll: true});
  }
  antigravity.hidden = !groups.size;
}

function retryFromNotice() {
  return runUpdateRetry("usage", refreshProviders);
}

function renderRefreshButton() {
  const busy = pending || Boolean(data?.refreshing);
  refreshButton.setAttribute("aria-disabled", String(busy));
  refreshButton.setAttribute("aria-busy", String(busy));
  refreshButton.classList.toggle("is-pending", busy);
}

function refreshProviders() {
  if (!pending && !data?.refreshing) return update(true);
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
