import {formatDisplayTime, textWithIdentifiers, valueLabel, recordUpdateSuccess, readWithRetries, recentlyObserved, retryDisplayedRead, EMPTY_LABELS, runUpdateRetry, setDisplayedReadError, BASE_PATH, SERVE_HOST} from "./common.js";
import {registerScreen} from "./shell.js";
import {DAY, displayTimeFromSeconds, forecast, quotaName, quotaRowTitle, quotaScope} from "./usage_display.js";
import {initializePayg, renderPayg, usePaygSnapshot, updatePayg, updateRemotePaygHosts} from "./usage_payg.js";
import {createSettingsHostRow} from "./settings_parts.js";

const view = document.getElementById("usage-content");
const refreshButton = document.getElementById("usage-refresh");
const antigravity = document.getElementById("usage-antigravity");
const antigravityLoading = document.getElementById("usage-antigravity-loading");
const antigravityWindows = document.getElementById("usage-antigravity-windows");
const percent = new Intl.NumberFormat("ja-JP", {style: "percent", maximumFractionDigits: 0});
let antigravityPending = false;
let antigravityData;
const providerNames = {claude: "Claude", codex: "Codex"};
const providers = Object.keys(providerNames);
let pending = false;
let manualPaygPending = false;
let timer;
let data;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function link(text, href) {
  const node = element("a", text);
  node.href = href;
  return node;
}

function values(parent, pairs) {
  const list = element("dl", "", "metric-details");
  for (const [label, value] of pairs) {
    if (value == null) continue;
    const row = element("div");
    const description = element("dd");
    description.append(...textWithIdentifiers(String(value)));
    row.append(element("dt", label), description);
    list.append(row);
  }
  if (list.childElementCount) parent.append(list);
}

function namedStatus(value, names) {
  return value != null && Object.hasOwn(names, value) ? names[value] : "";
}

function remaining(seconds) {
  const hours = Math.max(0, Math.floor(seconds / 3600));
  const days = Math.floor(hours / 24);
  if (!hours) return "1時間未満";
  return (days ? `${days}日` : "") + (hours % 24 ? `${hours % 24}時間` : "") + "後";
}

function resetTime(seconds, now) {
  const clock = displayTimeFromSeconds(seconds);
  return Number.isFinite(seconds) && seconds > now ? `${clock}（${remaining(seconds - now)}）` : clock;
}

function forecastText(result) {
  switch (result.kind) {
    case "reached": return "上限に到達";
    case "exhausted": return `上限に達する見込み: ${displayTimeFromSeconds(result.at)}`;
    case "expired":
    case "zero": return "";
    default: return "";
  }
}

function predictionFor(window, now) {
  return Number.isFinite(window.resets_at) && window.resets_at <= now ? {kind: "expired"} : forecast(window, now);
}

function usageProgress(title, fraction, warned) {
  const progress = element("progress");
  progress.max = 100;
  progress.value = fraction;
  progress.setAttribute("aria-label", `${title}の使用率`);
  progress.title = `使用率 ${percent.format(fraction / 100)}`;
  if (warned) progress.dataset.warning = "";
  return progress;
}

function windowTrack(row, title, fraction, duration, resetAt, now, reached = false) {
  const elapsed = (now - resetAt + duration) / duration;
  const hasElapsed = Number.isFinite(resetAt) && elapsed >= 0 && elapsed < 1;
  if (!Number.isFinite(fraction) && !hasElapsed) return;
  const bar = element("div", "", "metric-track");
  if (Number.isFinite(fraction)) bar.append(usageProgress(title, fraction, reached));
  const segments = duration === 7 * DAY ? 7 : duration === 5 * 3600 ? 5 : 0;
  if (segments === 5) bar.dataset.period = "five-hour";
  for (let index = 1; index < segments; index += 1) {
    const tick = element("span", "", "metric-tick");
    tick.style.insetInlineStart = `${100 * index / segments}%`;
    tick.setAttribute("aria-hidden", "true");
    bar.append(tick);
  }
  if (hasElapsed) {
    const marker = element("span", `期間の経過 ${Math.round(100 * elapsed)}%`, "metric-marker");
    bar.style.setProperty("--metric-marker-position", `${100 * elapsed}%`);
    const needle = element("span", "", "metric-needle");
    needle.setAttribute("aria-hidden", "true");
    bar.append(needle, marker);
  }
  row.append(bar);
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
  return {...latest, used_percent: reading.used_percent, usage_observed_at: measuredAt(reading)};
}

// pyfltr: allow-comment 枠の名前を主に、使用率は同じ行の補助の文字に下げる。値はバーのツールチップと読み上げでも得られる。
function rowHead(heading, percentText) {
  const head = element("div", "", "metric-row-head");
  head.append(heading);
  if (percentText) head.append(element("span", percentText, "metric-percent"));
  return head;
}

function warned(prediction) {
  return ["reached", "exhausted"].includes(prediction.kind);
}

function appendForecast(row, id, prediction, measured) {
  const forecastLabel = measured || prediction.kind === "reached" ? forecastText(prediction) : "";
  if (!forecastLabel) return;
  const warning = warned(prediction);
  const forecastNote = element("p", "", warning ? "metric-warning" : "");
  forecastNote.append(...textWithIdentifiers(forecastLabel));
  if (warning) {
    forecastNote.id = `${id}-forecast`;
    forecastNote.tabIndex = -1;
  }
  row.append(forecastNote);
}

function quota(window, now, id, prediction, sharedPeriod) {
  const row = element("article", "", "list-row metric-row");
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
  if (Number.isFinite(window.resets_at)) values(row, [["次回リセット", resetTime(window.resets_at, now)]]);
  appendForecast(row, id, prediction, measured);
  return row;
}

const remoteUsage = new Map();
let remoteHostList = [];
const accountWrites = new Map();
const accountDrafts = new Map();
const accountOpen = new Map();
const MARGIN_KEYS = new Set(["claude_worker_quota_margin_percent", "codex_worker_quota_margin_percent"]);
const CODEX_RESERVE_KEYS = new Set(["codex_worker_quota_guard", "codex_worker_quota_margin_percent"]);
const CODEX_RESERVE_OVERRIDDEN = "自動リセットで無効扱い";

function accountStatusId(prefix, key) {
  return `${prefix}-${key}-status`;
}

async function saveAccountSetting(host, engine, accountKey, key, value, statusId) {
  accountWrites.set(statusId, {pending: true});
  if (data) render(data);
  try {
    await request("/api/usage/account-setting", {host, engine, account_key: accountKey, key, value});
    accountWrites.set(statusId, {message: "保存しました。"});
    accountDrafts.delete(`${engine}:${key}`);
    if (host) await updateRemoteUsage(host, true);
    else {
      const updated = await request("/api/usage");
      data = {...updated, refresh_failures: data?.refresh_failures, last_refresh_at: data?.last_refresh_at};
    }
  } catch (error) {
    accountWrites.set(statusId, {message: `保存できませんでした。${error.message}`, failed: true});
  }
  if (data) render(data);
  document.getElementById(statusId)?.focus({preventScroll: true});
}

function accountSettingsTarget(engine, members) {
  const target = members.find(member => !member.host && member.usage?.account_settings?.[engine]) ??
    members.find(member => member.usage?.account_settings?.[engine]);
  const accountKey = target?.usage.accounts?.[engine]?.key ?? null;
  return accountKey ? {target, accountKey} : null;
}

function accountSettingValue(item) {
  const value = valueLabel(item.key, item, item.value);
  return MARGIN_KEYS.has(item.key) && item.value !== "" ? `${value}%` : value;
}

// pyfltr: allow-comment 設定画面の設定行と同じ部品で、設定ごとに「設定項目名と現在値」の行として畳む。
// pyfltr: allow-comment 廃止したホストの保存値が移されずに残っていれば、既定値で動いていることと移す時機を示す。
function appendUnmovedNote(section, engine, members) {
  const unmoved = (members.find(member => !member.host)?.usage?.unmoved_account_settings ?? [])
    .filter(entry => entry.key.startsWith(`${engine}_`));
  if (!unmoved.length) return;
  const values = unmoved.map(entry => `${entry.key}=${entry.value}`).join("、");
  section.append(element("p",
    `この端末の保存値に、アカウントの設定へ移していない値があります（${values}）。` +
    "今は既定値で動きます。利用枠を観測してアカウントを識別すると、そのアカウントの設定へ移します。",
    "metric-warning"));
}

function renderAccountSettings(section, engine, suffix, members) {
  const found = accountSettingsTarget(engine, members);
  if (!found) {
    const observed = section.childElementCount > 1;
    if (!observed && !(engine === "claude" && members.some(member => !member.host))) return;
    const text = observed
      ? "このアカウントを識別できないため、アカウントごとの設定はできません。設定は既定値で動きます。"
      : "利用枠をまだ観測していません。";
    section.append(element("p", text, observed ? "secondary-text" : "empty-state"));
    appendUnmovedNote(section, engine, members);
    return;
  }
  const {target, accountKey} = found;
  const prefix = `usage-${engine}${suffix}-account-settings`;
  const items = target.usage.account_settings[engine];
  const autoReset = items.some(item => item.key === "codex_auto_reset" && item.value === "true");
  const group = element("div", "", "account-settings");
  group.id = prefix;
  group.setAttribute("role", "group");
  const heading = element("h4", "アカウントの設定", "account-settings-title");
  heading.id = `${prefix}-heading`;
  group.setAttribute("aria-labelledby", heading.id);
  group.append(heading);
  const guardOff = items.some(item => item.key === `${engine}_worker_quota_guard` && item.value === "false");
  for (const item of items) {
    if (guardOff && MARGIN_KEYS.has(item.key)) continue;
    const id = `${prefix}-${item.key}`;
    const statusId = accountStatusId(prefix, item.key);
    const write = accountWrites.get(statusId);
    const busy = write?.pending === true;
    const block = element("details", "", "settings-row");
    block.dataset.setting = item.key;
    block.dataset.openKey = id;
    block.open = accountOpen.get(id) ?? false;
    block.addEventListener("toggle", () => accountOpen.set(id, block.open));
    const overridden = autoReset && CODEX_RESERVE_KEYS.has(item.key);
    const summary = element("summary");
    summary.append(element("strong", item.key, "settings-row-label"),
      element("span", overridden ? CODEX_RESERVE_OVERRIDDEN : accountSettingValue(item), "settings-current-values"));
    const description = element("p", item.choices.length ? item.description : `${item.description}。${item.format}で入力する。`,
      "secondary-text setting-description");
    description.id = `${id}-hint`;
    summary.setAttribute("aria-describedby", description.id);
    const form = element("form", "", "settings-item-form");
    form.noValidate = true;
    const rows = element("div", "", "settings-host-rows");
    const {wrapper, label, value} = createSettingsHostRow("", item.key);
    label.htmlFor = id;
    label.className = "visually-hidden";
    let input;
    if (item.choices.length) {
      input = element("select");
      for (const choice of item.choices) input.append(new Option(valueLabel(item.key, item, choice), choice));
    } else {
      input = element("input");
      input.type = "number";
      input.inputMode = "decimal";
      input.min = "0";
      input.max = "99.99";
      input.step = "any";
      if (Object.hasOwn(EMPTY_LABELS, item.key)) input.placeholder = EMPTY_LABELS[item.key];
    }
    value.append(input);
    if (MARGIN_KEYS.has(item.key)) value.append(element("span", "%", "settings-input-unit"));
    input.id = id;
    input.name = item.key;
    input.value = accountDrafts.get(`${engine}:${item.key}`) ?? item.value;
    input.disabled = busy;
    input.setAttribute("aria-describedby", description.id);
    if (overridden) {
      wrapper.append(element("p", `保存値は${accountSettingValue(item)}です。codex_auto_resetがONの間は週次枠の取り置きで委譲を止めず、` +
        "利用上限に届いた時にリセット権を使います。", "settings-row-note secondary-text"));
    }
    const start = target.usage.codex_fast_start;
    if (item.key === "codex_fast_mode" && item.value === "auto" && start) {
      const speed = start.speed ? `${start.speed}（${start.source}）` : start.source;
      wrapper.append(element("p", `最後の起動時判定: ${speed}`, "settings-row-note secondary-text"));
    }
    rows.append(wrapper);
    const status = element("p", write?.message ?? "", "settings-item-result secondary-text");
    status.id = statusId;
    status.tabIndex = -1;
    status.setAttribute("role", write?.failed ? "alert" : "status");
    input.addEventListener("input", () => {
      accountDrafts.set(`${engine}:${item.key}`, input.value);
      accountWrites.delete(statusId);
      input.removeAttribute("aria-invalid");
      status.textContent = "";
      status.setAttribute("role", "status");
    });
    const footer = element("div", "", "form-actions");
    footer.append(status);
    const save = element("button", "保存", "button-primary");
    save.type = "submit";
    save.id = `${id}-save`;
    save.disabled = busy;
    footer.append(save);
    form.addEventListener("submit", event => {
      event.preventDefault();
      if (!item.choices.length) {
        // 数値でない入力も空欄と同じ値になるので、空欄の受け付けはbadInputで区別する。  // pyfltr: allow-comment
        const blank = input.value.trim() === "" && !input.validity.badInput;
        const number = Number(input.value);
        const valid = blank
          ? Object.hasOwn(EMPTY_LABELS, item.key)
          : input.value.trim() !== "" && Number.isFinite(number) && number >= 0 && number < 100;
        if (!valid) {
          accountWrites.set(statusId, {message: `保存していません。${item.format}で入力してください。`, failed: true});
          status.textContent = accountWrites.get(statusId).message;
          status.setAttribute("role", "alert");
          input.setAttribute("aria-invalid", "true");
          return;
        }
      }
      void saveAccountSetting(target.host, engine, accountKey, item.key, input.value, statusId);
    });
    form.append(rows, footer);
    const body = element("div", "", "settings-row-body");
    body.append(description, form);
    block.append(summary, body);
    group.append(block);
  }
  section.append(group);
  appendUnmovedNote(section, engine, members);
}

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
  // pyfltr: allow-comment 開閉の直後に届くtoggleより先に描き直してもユーザーが開いた状態を失わないよう、作り直す前の画面の開閉を写す。
  for (const block of view.querySelectorAll("details[data-open-key]")) {
    accountOpen.set(block.dataset.openKey, block.open);
  }
  const now = Date.now() / 1000;
  const url = {
    claude: "https://claude.ai/settings/usage?from=cc_cli_limit_message",
    codex: "https://chatgpt.com/settings/usage?tab=overview",
  };
  const body = document.createDocumentFragment();
  const entries = hostEntries(payload, reportFailure);
  const notices = element("div", "", "usage-host-notices");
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
  const shownEngines = providers.filter(engine => entries.some(entry => entry.usage));
  // pyfltr: allow-comment 公式の利用状況へのリンクは、画面上部の縦の領域を増やさないよう再取得ボタンと同じ行に置く。
  const links = document.getElementById("usage-official-links");
  links.replaceChildren(...shownEngines.map(engine => link(`${providerNames[engine]}の公式の利用状況を開く`, url[engine])));
  links.hidden = !shownEngines.length;
  for (const engine of providers) {
    const name = providerNames[engine];
    const sections = new Map();
    for (const entry of entries) {
      if (!entry.usage) continue;
      const account = entry.usage.accounts?.[engine]?.key;
      const key = account ? `account:${account}` : `host:${entry.host}`;
      if (!sections.has(key)) sections.set(key, []);
      sections.get(key).push(entry);
    }
    for (const members of sections.values()) {
      const hosts = members.map(member => hostName(member.host));
      const own = members.some(member => !member.host);
      const suffix = own ? "" : `-${encodeURIComponent(members[0].host)}`;
      const section = element("section", "", "metric-section");
      const provider = element("header", "", "metric-provider");
      const heading = element("h3", `${name}（${hosts.join("・")}）`, "section-heading");
      heading.id = `usage-${engine}${suffix}`;
      heading.tabIndex = -1;
      section.setAttribute("aria-labelledby", heading.id);
      provider.append(heading);
      section.append(provider);
      for (const member of members) {
        const failure = member.failure?.(engine);
        if (failure || member.failed?.(engine)) {
          section.append(element("p", `${hostName(member.host)}の利用枠を取得できません。${failure ?? ""}`, "secondary-text"));
        }
      }

      if (engine === "claude" && own && payload.claude_quota_guard?.blocked) {
        const choices = accountSettingsTarget(engine, members)
          ? "リセットを待つか、下の「アカウントの設定」で週次枠の保護を無効にするか余裕幅を調整してください。"
          : "リセットを待つか、設定画面で週次枠の保護を無効にするか余裕幅を調整してください。";
        section.append(element("p", `週次枠の保護で、${SERVE_HOST}からのClaudeのサブスクリプション委譲の新規起動を止めています` +
          `。${payload.claude_quota_guard.forecast}。${choices}`, "metric-warning"));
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
          const group = element("section", "", "metric-quota-group");
          group.append(element("h4", scope));
          groups.set(scope, group);
          section.append(group);
        }
        const id = `usage-${engine}${suffix}-quota-${encodeURIComponent(JSON.stringify([window.window_id, window.scope]))}`;
        const prediction = predictionFor(window, now);
        groups.get(scope).append(quota(window, now, id, prediction, periods.get(periodKey(window)) > 1));
      }
      const recovery = element("div", "", "metric-recovery");
      const recoveryHeading = element("h4", "リセット権", "section-heading");
      recoveryHeading.id = `usage-${engine}${suffix}-recovery`;
      recoveryHeading.tabIndex = -1;
      recovery.append(recoveryHeading);
      if (engine !== "claude") {
        const metadata = members.map(member => member.usage.metadata?.[engine] ?? {})
          .find(value => value.reset_available_count != null || value.reset_credit_details) ?? {};
        const available = metadata.reset_available_count;
        if (available != null) values(recovery, [["在庫", `${available}回`]]);
        for (const right of metadata.reset_credit_details ?? []) {
          const kind = namedStatus(right.resetType, {codexRateLimits: "Codexの利用枠"});
          const state = namedStatus(right.status, {used: "使用済み", available: "利用可能"});
          if (kind && state) recovery.append(element("p", `${kind} · ${state}`));
        }
      }
      if (recovery.childElementCount > 1) section.append(recovery);
      // pyfltr: allow-comment アカウントを確認できない端末は同じアカウントの端末とまとめられないため、別に示す理由を添える。
      if (section.childElementCount > 1 && !members[0].usage.accounts?.[engine]?.key &&
          entries.filter(entry => entry.usage).length > 1) {
        section.append(element("p", `${hosts.join("・")}の${name}のアカウントを確認できないため、他の端末とまとめていません。` +
          "アカウントの確認に失敗している場合は、その端末で利用枠を再取得してください。", "secondary-text"));
      }
      renderAccountSettings(section, engine, suffix, members);
      if (section.childElementCount > 1) body.append(section);
    }
  }
  const active = document.activeElement;
  const activeSubmit = view.contains(active) && active.matches('button[type="submit"]') ? active.getBoundingClientRect() : null;
  const wasVisibleSubmit = activeSubmit && activeSubmit.bottom > 0 && activeSubmit.top < window.innerHeight;
  let focusTarget;
  if (view.contains(active) && active.id) {
    focusTarget = [...body.querySelectorAll("[id]")].find(node => node.id === active.id);
  }
  if (!focusTarget && view.contains(active) && active.tagName === "A") {
    focusTarget = [...body.querySelectorAll("a")].find(link => link.href === active.href);
  }
  for (const child of [...view.children]) {
    if (child !== antigravity) child.remove();
  }
  antigravity.before(body);
  if (focusTarget) {
    focusTarget.focus({preventScroll: true});
    if (wasVisibleSubmit) focusTarget.scrollIntoView({block: "nearest"});
  }
}

async function updateRemoteUsage(host, force) {
  const state = remoteUsage.get(host) ?? {};
  remoteUsage.set(host, {...state, pending: true});
  try {
    const result = await readWithRetries(() => request("/api/usage/remote", {host, force}), {manual: force});
    remoteUsage.set(host, {usage: result.usage ?? state.usage, error: result.error, pending: false, manual: force});
  } catch (error) {
    remoteUsage.set(host, {usage: state.usage, error: error.message || "取得できません。", pending: false, manual: force});
  }
  if (data && remoteHostList.includes(host)) render(data);
}

function useRemoteHosts(payload) {
  remoteHostList = Array.isArray(payload.payg_remote_hosts) ? [...new Set(payload.payg_remote_hosts)] : [];
  for (const [host, cached] of Object.entries(payload.remote_usage ?? {})) {
    if (!remoteUsage.has(host)) remoteUsage.set(host, {usage: cached.usage, error: cached.error, pending: false});
  }
}

function updateRemotes(force) {
  return Promise.all(remoteHostList.map(host => updateRemoteUsage(host, force)));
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
  if (pending) return;
  pending = true;

  renderRefreshButton();
  const loading = document.getElementById("usage-loading");
  loading.hidden = Boolean(data);
  let displayedFailure = false;
  let remotesStarted = false;
  const startRemotes = () => {
    if (remotesStarted) return;
    remotesStarted = true;
    void updateRemotes(force);
  };
  if (data) startRemotes();
  try {
    for (const delay of [0, 1500]) {
      if (delay) await new Promise(resolve => setTimeout(resolve, delay));
      try {
        if (!data) {
          const requestedAt = Date.now();
          data = await request("/api/usage");
          usePaygSnapshot(data.payg_snapshot, requestedAt);
          updateRemotePaygHosts(data.payg_remote_hosts);
          useRemoteHosts(data);
          startRemotes();
          render(data, false);
          loading.hidden = data.windows.length > 0 || Boolean(data.last_refresh_at);
          if (!force && data.refresh_due === false) {
            refreshButton.hidden = false;
            recordUpdateSuccess("usage", "refresh");
            return;
          }
        }
        data = await request("/api/usage/refresh", {force: force && !delay});
        const failed = Boolean(data.refresh_failures?.length);
        displayedFailure = Boolean(delay) && failed && (force || !quietFailure(data));
        render(data, displayedFailure);
        if (!failed) {
          refreshButton.hidden = false;
          recordUpdateSuccess("usage", "refresh");
          return;
        }
      } catch {
        // pyfltr: allow-comment 前回の値は次の取得が成功するまで表示する。
      }
    }
    if (!force && quietFailure(data)) {
      refreshButton.hidden = false;
      retryDisplayedRead("usage", "refresh", () => update(false));
      return;
    }
    if (data) {
      if (!displayedFailure) render(data, true);
    }
    refreshButton.hidden = true;
    setDisplayedReadError("usage", "refresh", "利用枠を取得できません。", () => update(false), retryFromNotice);
  } finally {
    pending = false;
    renderRefreshButton();
    loading.hidden = true;
  }
}

async function updateAntigravity(force) {
  if (antigravityPending) return;
  antigravityPending = true;
  if (!antigravity.hidden) {
    antigravityLoading.hidden = false;
  }
  try {
    const result = await request("/api/usage/antigravity", {force});
    renderAntigravity(result);
    antigravityData = result;
  } catch {
    if (antigravityData) renderAntigravity(antigravityData);
  } finally {
    antigravityPending = false;
    antigravityLoading.hidden = true;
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
    const group = element("section", "", "metric-quota-group");
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", name);
    group.append(element("h4", name));
    const titles = new Map();
    for (const window of windows.slice().sort((left, right) => Number(isWeekly(right)) - Number(isWeekly(left)))) {
      const row = element("article", "", "list-row metric-row");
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
      if (!expired && Number.isFinite(window.resets_at)) values(row, [["次回リセット", resetTime(window.resets_at, now)]]);
      appendForecast(row, id, prediction, showRemaining);
      group.append(row);
    }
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

function updateProviders(force) {
  void updateAntigravity(force);
  return update(force);
}

function retryFromNotice() {
  return runUpdateRetry("usage", refreshProviders);
}

const REFRESH_MS = 300_000;
let paygUpdatedAt = -Infinity;
// pyfltr: allow-comment 利用枠を表示していない間も更新し、画面を切り替えた時に取得を待たせない。タブへ戻った時は間隔を過ぎた時だけ取り直す。
function updateBackgroundPayg() {
  paygUpdatedAt = Date.now();
  void updatePayg();
}

function renderRefreshButton() {
  const busy = pending || manualPaygPending;
  if (busy) refreshButton.setAttribute("aria-disabled", "true");
  else refreshButton.removeAttribute("aria-disabled");
  refreshButton.setAttribute("aria-busy", String(busy));
  refreshButton.textContent = busy ? "再取得中" : "再取得";
}

async function refreshProviders() {
  if (pending || manualPaygPending) return;
  manualPaygPending = true;
  renderRefreshButton();
  try {
    paygUpdatedAt = Date.now();
    await Promise.all([updateProviders(true), updatePayg({manual: true})]);
  } finally {
    manualPaygPending = false;
    renderRefreshButton();
  }
}

function visibility() {
  clearInterval(timer);
  if (document.hidden) return;
  updateProviders(false);
  if (Date.now() - paygUpdatedAt >= REFRESH_MS) updateBackgroundPayg();
  timer = setInterval(() => {
    updateProviders(false);
    updateBackgroundPayg();
  }, REFRESH_MS);
}

registerScreen("usage", {init: () => {
  initializePayg();
  refreshButton.addEventListener("click", refreshProviders);
  document.addEventListener("visibilitychange", visibility);
  document.addEventListener("atk-screen-change", event => {
    if (event.detail === "usage") renderPayg();
  });
  visibility();
}});
