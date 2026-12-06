import {formatDisplayTime, recordUpdateSuccess, runUpdateRetry, setDisplayedReadError, BASE_PATH, SERVE_HOST} from "./common.js";
import {registerScreen} from "./shell.js";
import {DAY, claudeResetScopeName, displayTimeFromSeconds, forecast, quotaName, quotaRowTitle, quotaScope} from "./usage_display.js";
import {initializePayg, renderPayg, usePaygSnapshot, updatePayg, updateRemotePaygHosts} from "./usage_payg.js";

const view = document.getElementById("usage-content");
const refreshButton = document.getElementById("usage-refresh");
const antigravity = document.getElementById("usage-antigravity");
const antigravityLoading = document.getElementById("usage-antigravity-loading");
const antigravityWindows = document.getElementById("usage-antigravity-windows");
const percent = new Intl.NumberFormat("ja-JP", {style: "percent", maximumFractionDigits: 1});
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
    row.append(element("dt", label), element("dd", String(value)));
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

function quota(window, now, id, prediction, sharedPeriod) {
  const row = element("article", "", "list-row metric-row");
  const title = quotaName(window);
  const rowTitle = quotaRowTitle(window, sharedPeriod);
  const heading = element("h5", rowTitle);
  heading.setAttribute('aria-label', sharedPeriod ? rowTitle : title);
  heading.id = id;
  heading.tabIndex = -1;
  row.append(heading);
  const fraction = window.used_percent;
  const measured = Number.isFinite(fraction);
  if (measured) {
    const reading = element("div", "", "metric-reading");
    reading.append(element("span", `使用率 ${fraction}%`, "metric-value"));
    row.append(reading);
  }
  windowTrack(row, sharedPeriod ? rowTitle : title, measured ? fraction : null, window.duration_seconds, window.resets_at, now,
    ["reached", "exhausted"].includes(prediction.kind));
  values(row, [["次回リセット", resetTime(window.resets_at, now)]]);
  const forecastLabel = measured || prediction.kind === "reached" ? forecastText(prediction) : "";
  if (forecastLabel) {
    const warning = ["reached", "exhausted"].includes(prediction.kind);
    const forecastNote = element("p", forecastLabel, warning ? "metric-warning" : "");
    if (warning) {
      forecastNote.id = `${id}-forecast`;
      forecastNote.tabIndex = -1;
    }
    row.append(forecastNote);
  }
  return row;
}

const resetDrafts = new Map();
const resetWrites = new Map();

function renderResetSetting(parent, engine, setting) {
  const form = element("form");
  form.method = "post";
  form.action = BASE_PATH + "/api/usage/reset-setting";
  const choice = element("input");
  choice.type = "checkbox";
  choice.name = "enabled";
  choice.id = `usage-${engine}-auto-reset`;
  choice.checked = resetDrafts.get(engine) ?? (setting?.enabled === true);
  const label = element("label", "手動リセットを推奨する");
  label.htmlFor = choice.id;
  const save = element("button", "保存");
  save.id = `${choice.id}-save`;
  save.type = "submit";
  const message = element("p", "", "secondary-text");
  message.id = `${choice.id}-status`;
  message.tabIndex = -1;
  message.setAttribute("role", "status");
  choice.setAttribute("aria-describedby", message.id);
  function reflect(focusStatus = false) {
    const write = resetWrites.get(engine);
    const saved = setting?.enabled == null ? setting?.error ?? "設定を読み取れません。" :
      "";
    message.textContent = [saved, write?.message].filter(Boolean).join(" ");
    if (write?.pending) {
      const progress = element("span", "", "inline-loading");
      progress.setAttribute("role", "progressbar");
      progress.setAttribute("aria-label", "保存中");
      message.append(" ", progress);
    }
    if (focusStatus) message.focus();
    choice.disabled = setting?.enabled == null || write?.pending === true;
    save.disabled = choice.disabled || choice.checked === setting.enabled;
  }
  choice.addEventListener("change", () => {
    resetDrafts.set(engine, choice.checked);
    resetWrites.delete(engine);
    reflect();
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (save.disabled) return;
    const enabled = choice.checked;
    resetWrites.set(engine, {pending: true});
    reflect(form.contains(document.activeElement));
    let failed = false;
    try {
      const updated = await request("/api/usage/reset-setting", {engine, enabled});
      resetWrites.set(engine, {message: "保存しました。"});
      resetDrafts.delete(engine);
      data = {...(data ?? updated), reset_settings: {...data?.reset_settings, [engine]: updated.reset_settings[engine]}};
      if (updated.observation_error) {
        setDisplayedReadError("usage", "refresh", updated.observation_error, () => update(false), retryFromNotice);
      }
    } catch (error) {
      failed = true;
      resetWrites.set(engine, {message: `保存できませんでした。${error.message}`});
    }
    if (data) render(data);
    const focused = document.activeElement;
    if (focused?.id === message.id) {
      focused.scrollIntoView({block: "nearest"});
      if (failed) document.getElementById(choice.id)?.focus({preventScroll: true});
    }
  });
  reflect();
  form.append(choice, label, save, message);
  parent.append(form);
}

const remoteUsage = new Map();
const rightWrites = new Map();
const EMPTY_RIGHT = Object.freeze({count: "1", until: ""});
// pyfltr: allow-comment 登録欄は、入力を始めた時のホストとアカウントの組に結び付け、組が変われば入力を捨てる。
const rightForms = new Map();
let remoteHostList = [];

function hostName(host) {
  return host || SERVE_HOST;
}

function rightLabel(right, windows) {
  const weekly = ["all", "weekly_all", "seven_day"].includes(right.scope);
  return weekly ? "週次リセット権" : `リセット権（${claudeResetScopeName(right.scope, windows)}）`;
}

function rightDeadline(until) {
  return `${formatDisplayTime(until, {monthDay: true, unknown: "期限不明"})}まで`;
}

function localInputValue(date) {
  const pad = value => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

async function saveRight(key, host, accountKey, payload, status) {
  const owner = {host, accountKey};
  rightWrites.set(key, {...owner, pending: true});
  if (data) render(data);
  try {
    await request("/api/usage/claude-reset-right", {host, account_key: accountKey, ...payload});
    rightWrites.set(key, {...owner, message: payload.operation === "add" ? "登録しました。" : "削除しました。"});
    if (payload.operation === "add") rightForms.delete(key);
    if (host) await updateRemoteUsage(host, true);
    else {
      const updated = await request("/api/usage");
      data = {...updated, refresh_failures: data?.refresh_failures, last_refresh_at: data?.last_refresh_at};
    }
  } catch (error) {
    rightWrites.set(key, {...owner, message: `保存できませんでした。${error.message}`, failed: true});
  }
  if (data) render(data);
  document.getElementById(status)?.focus({preventScroll: true});
}

function validRights(members, now) {
  return members.flatMap(({host, usage}) => (usage.claude_inventory ?? [])
    .filter(right => right.count > 0 && Date.parse(right.until) > now * 1000)
    .map(right => ({host, usage, right})));
}

function renderRights(recovery, key, members, windows, now) {
  const prefix = `usage-claude-right-${key}`;
  const list = element("ul", "", "usage-reset-rights");
  for (const {host, usage, right} of validRights(members, now)) {
    const item = element("li");
    item.append(element("span", `${rightLabel(right, windows)} ${right.count}回（${rightDeadline(right.until)}）`));
    if (right.id) {
      const remove = element("button", "削除", "button-secondary");
      remove.type = "button";
      remove.id = `${prefix}-remove-${encodeURIComponent(right.id)}`;
      remove.setAttribute("aria-label", `${rightLabel(right, windows)}（${rightDeadline(right.until)}）を削除`);
      remove.disabled = rightWrites.get(key)?.pending === true;
      remove.addEventListener("click", () => {
        void saveRight(key, host, usage.accounts?.claude?.key ?? null, {operation: "remove", id: right.id}, `${prefix}-status`);
      });
      item.append(remove);
    }
    list.append(item);
  }
  if (list.childElementCount) recovery.append(list);
  const target = members.find(member => !member.host) ?? members[0];
  if (!target || target.usage.legacy) return;
  const owner = {host: target.host, accountKey: target.usage.accounts?.claude?.key ?? null};
  const sameOwner = state => state && state.host === owner.host && state.accountKey === owner.accountKey;
  const formState = sameOwner(rightForms.get(key)) ? rightForms.get(key) : null;
  const draft = formState?.draft ?? EMPTY_RIGHT;
  const stored = rightWrites.get(key);
  const write = stored && members.some(member => member.host === stored.host) ? stored : undefined;
  const status = element("p", write?.message ?? "", "secondary-text");
  status.id = `${prefix}-status`;
  status.tabIndex = -1;
  status.setAttribute("role", write?.failed ? "alert" : "status");
  if (write?.pending) {
    const progress = element("span", "", "inline-loading");
    progress.setAttribute("role", "progressbar");
    progress.setAttribute("aria-label", "保存中");
    status.append(progress);
  }
  if (!formState) {
    const open = element("button", "リセット権を登録", "button-secondary");
    open.type = "button";
    open.id = `${prefix}-open`;
    open.disabled = write?.pending === true;
    open.addEventListener("click", () => {
      rightForms.set(key, {...owner, draft: EMPTY_RIGHT});
      rightWrites.delete(key);
      if (discardNotices.delete(owner.host)) renderDiscardNotices();
      if (data) render(data);
      document.getElementById(`${prefix}-count`)?.focus();
    });
    recovery.append(open, status);
    return;
  }
  const form = element("form", "", "usage-reset-right-form");
  const fields = [["count", "回数", "number"], ["until", "期限", "datetime-local"]].map(([name, label, type]) => {
    const field = element("div", "", "settings-field");
    const input = element("input");
    input.type = type;
    input.id = `${prefix}-${name}`;
    input.name = name;
    input.required = true;
    input.value = draft[name];
    if (name === "count") {
      input.min = "1";
      input.step = "1";
      input.inputMode = "numeric";
    } else input.min = localInputValue(new Date());
    input.disabled = write?.pending === true;
    input.addEventListener("input", () => {
      formState.draft = {...formState.draft, [name]: input.value};
    });
    const caption = element("label", label);
    caption.htmlFor = input.id;
    field.append(caption, input);
    return field;
  });
  const save = element("button", "登録", "button-secondary");
  save.type = "submit";
  save.id = `${prefix}-save`;
  save.disabled = write?.pending === true;
  const cancel = element("button", "キャンセル", "button-secondary");
  cancel.type = "button";
  cancel.id = `${prefix}-cancel`;
  cancel.disabled = write?.pending === true;
  cancel.addEventListener("click", () => {
    rightForms.delete(key);
    rightWrites.delete(key);
    if (data) render(data);
    document.getElementById(`${prefix}-open`)?.focus();
  });
  form.setAttribute("aria-label", "リセット権の登録");
  form.addEventListener("submit", event => {
    event.preventDefault();
    const count = Number(form.elements.count.value);
    const until = new Date(form.elements.until.value);
    if (!Number.isInteger(count) || count < 1 || Number.isNaN(until.getTime())) return;
    void saveRight(key, formState.host, formState.accountKey,
      {operation: "add", count, until: until.toISOString(), scope: "weekly_all"}, status.id);
  });
  form.append(...fields, save, cancel, status);
  recovery.append(form);
}

function refreshFailure(usage, engine) {
  return usage.refresh_failures?.find(message => message.startsWith(providerNames[engine] + ":"));
}

function hostEntries(payload, reportFailure) {
  const localFailed = engine => reportFailure &&
    (Boolean(refreshFailure(payload, engine)) || !payload.refresh_failures?.length);
  const entries = [{host: "", usage: payload, failed: localFailed}];
  for (const host of remoteHostList) {
    const state = remoteUsage.get(host) ?? {pending: true};
    const failure = engine => state.usage && !state.usage.legacy ? refreshFailure(state.usage, engine) : "";
    entries.push({host, usage: state.usage, error: state.error, pending: state.pending, failure});
  }
  return entries;
}

let lastReportFailure = false;
const seenAccounts = new Map();
const discardNotices = new Set();
const accountNotices = document.getElementById("usage-account-notices");

// pyfltr: allow-comment 状態領域は常設し、通知の増減だけを反映する。同じ文の再挿入で読み上げを繰り返さない。
function renderDiscardNotices() {
  const shown = new Map([...accountNotices.children].map(node => [node.dataset.host, node]));
  for (const [host, node] of shown) {
    if (!discardNotices.has(host)) node.remove();
  }
  for (const host of discardNotices) {
    if (shown.has(host)) continue;
    const notice = element("div", "", "usage-account-notice");
    notice.dataset.host = host;
    const close = element("button", "×", "usage-account-notice-close");
    close.type = "button";
    close.setAttribute("aria-label", `${hostName(host)}の取消の通知を閉じる`);
    close.addEventListener("click", () => {
      discardNotices.delete(host);
      renderDiscardNotices();
      refreshButton.focus();
    });
    notice.append(element("span", `${hostName(host)}のClaudeのアカウントが変わったため、リセット権の入力を取り消しました。`), close);
    accountNotices.append(notice);
  }
}

// pyfltr: allow-comment 区画の描画によらず、アカウントが変わったホストの入力と結果の表示を捨てる。区画は統合・分離で描画されないことがある。
function reconcileAccounts(entries) {
  for (const entry of entries) {
    if (entry.usage) seenAccounts.set(entry.host, entry.usage.accounts?.claude?.key ?? null);
  }
  const changed = state => state && state.pending !== true && seenAccounts.has(state.host) &&
    seenAccounts.get(state.host) !== state.accountKey;
  for (const [key, form] of rightForms) {
    if (!changed(form) || rightWrites.get(key)?.pending === true) continue;
    rightForms.delete(key);
    if (form.draft.count !== EMPTY_RIGHT.count || form.draft.until !== EMPTY_RIGHT.until) discardNotices.add(form.host);
  }
  for (const [key, write] of rightWrites) {
    if (changed(write)) rightWrites.delete(key);
  }
}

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
  reconcileAccounts(entries);
  renderDiscardNotices();
  const notices = element("div", "", "usage-host-notices");
  for (const entry of entries) {
    if (entry.error) notices.append(element("p", `${hostName(entry.host)}の利用枠を取得できません。${entry.error}`, "secondary-text"));
    if (entry.usage?.legacy) {
      const latest = (entry.usage.windows ?? []).reduce((stamp, window) =>
        Number.isFinite(window.observed_at) ? Math.max(stamp, window.observed_at) : stamp, -Infinity);
      const observed = Number.isFinite(latest) ? `最後の観測: ${displayTimeFromSeconds(latest)}` : "";
      notices.append(element("p", `${hostName(entry.host)}: SSH先のatkを更新してください。${observed}`, "secondary-text"));
    }
  }
  if (notices.childElementCount) body.append(notices);
  const shownEngines = providers.filter(engine => entries.some(entry => entry.usage));
  if (shownEngines.length) {
    const links = element("nav", "", "usage-official-links");
    links.setAttribute("aria-label", "公式の利用状況");
    for (const engine of shownEngines) links.append(link(`${providerNames[engine]}の公式の利用状況を開く`, url[engine]));
    body.append(links);
  }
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
        const choices = validRights(members, now).length ?
          "リセットを待つか、リセット権を使うか、設定のclaude_worker_quota_guardで解除してください。" :
          "リセットを待つか、設定のclaude_worker_quota_guardで解除してください。";
        section.append(element("p", `週次のペース保護で、${SERVE_HOST}からのClaudeのサブスクリプション委譲の新規起動を止めています` +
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
          const previous = merged.get(windowKey);
          if (!previous || (settled.observed_at ?? -Infinity) > (previous.observed_at ?? -Infinity)) merged.set(windowKey, settled);
        }
      }
      const rows = [...merged.values()];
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
      if (engine === "claude") {
        renderRights(recovery, encodeURIComponent(members[0].host || "self"), members, rows, now);
        if (own) renderResetSetting(recovery, engine, payload.reset_settings?.[engine]);
      } else {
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
    const result = await request("/api/usage/remote", {host, force});
    remoteUsage.set(host, {usage: result.usage ?? state.usage, error: result.error, pending: false});
  } catch (error) {
    remoteUsage.set(host, {usage: state.usage, error: error.message || "取得できません。", pending: false});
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
        displayedFailure = Boolean(delay) && failed;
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
      row.append(heading);
      const expired = Number.isFinite(window.resets_at) && window.resets_at <= now;
      const showRemaining = Number.isFinite(window.remaining_fraction) && !expired;
      if (showRemaining) {
        const reading = element("div", "", "metric-reading");
        reading.append(element("span", `使用率 ${percent.format(1 - window.remaining_fraction)}`, "metric-value"));
        row.append(reading);
      }
      windowTrack(row, `${name}・${title}`, showRemaining ? 100 * (1 - window.remaining_fraction) : null,
        duration, window.resets_at, now);
      if (!expired) values(row, [["次回リセット", resetTime(window.resets_at, now)]]);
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

function updateVisiblePayg() {
  if (document.body.dataset.screen === "usage") return updatePayg();
}

function renderRefreshButton() {
  const busy = pending || manualPaygPending;
  refreshButton.disabled = busy;
  refreshButton.setAttribute("aria-busy", String(busy));
  refreshButton.textContent = busy ? "再取得中" : "再取得";
}

async function refreshProviders() {
  if (manualPaygPending) return;
  manualPaygPending = true;
  renderRefreshButton();
  try {
    await Promise.all([updateProviders(true), updateVisiblePayg()]);
  } finally {
    manualPaygPending = false;
    renderRefreshButton();
  }
}

function visibility() {
  clearInterval(timer);
  if (document.hidden) return;
  updateProviders(false);
  timer = setInterval(() => {
    updateProviders(false);
    updateVisiblePayg();
  }, 300000);
}

registerScreen("usage", {init: () => {
  initializePayg();
  let pendingDirectPaygRead = document.body.dataset.screen === "usage";
  const onVisibility = () => {
    if (pendingDirectPaygRead && !document.hidden) {
      pendingDirectPaygRead = false;
      updateVisiblePayg();
    }
    visibility();
  };
  refreshButton.addEventListener("click", refreshProviders);
  document.addEventListener("visibilitychange", onVisibility);
  document.addEventListener("atk-screen-change", event => {
    if (event.detail === "usage") renderPayg();
    else pendingDirectPaygRead = false;
  });
  onVisibility();
}});
