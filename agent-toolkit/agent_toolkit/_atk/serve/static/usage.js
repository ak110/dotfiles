import {recordUpdateSuccess, setDisplayedReadError, BASE_PATH} from "./common.js";
import {registerScreen} from "./shell.js";
import {DAY, claudeResetScopeName, displayTimeFromSeconds, forecast, quotaName, quotaScope} from "./usage_display.js";

const view = document.getElementById("usage-content");
const refreshButton = document.getElementById("usage-refresh");
const overview = document.getElementById("usage-overview");
const attention = document.getElementById("usage-attention");
const antigravity = document.getElementById("usage-antigravity");
const antigravityStatus = document.getElementById("usage-antigravity-status");
const antigravityObservation = document.getElementById("usage-antigravity-observation");
const antigravityLoading = document.getElementById("usage-antigravity-loading");
const antigravityRefreshScope = document.getElementById("usage-antigravity-refresh-scope");
const antigravityWindows = document.getElementById("usage-antigravity-windows");
const percent = new Intl.NumberFormat("ja-JP", {style: "percent", maximumFractionDigits: 1});
let antigravityPending = false;
let antigravityData;
const providerNames = {claude: "Claude", codex: "Codex"};
const providers = Object.keys(providerNames);
let pending = false;
let timer;
let data;
let refreshed = false;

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
  return value == null ? "未取得" : Object.hasOwn(names, value) ? names[value] : "不明";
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
    case "sufficient": return `リセットまでもつ見込み（リセット時点で約${result.percent}%）。`;
    case "expired":
    case "zero": return "";
    case "early": return "観測時点の経過が短いか期間外のため見込みは出せません。";
    default: return "使用率・期間・リセット日時のいずれかが不明のため見込みは出せません。";
  }
}

function predictionFor(window, now) {
  return Number.isFinite(window.resets_at) && window.resets_at <= now ? {kind: "expired"} : forecast(window, now);
}

function usageProgress(title, fraction, stale, warned) {
  const progress = element("progress");
  progress.max = 100;
  progress.value = fraction;
  progress.setAttribute("aria-label", `${title}の${stale ? "前回の" : ""}使用率`);
  if (warned) progress.dataset.warning = "";
  return progress;
}

function observationMark(id, description, warning = true) {
  const hint = element("details", "", "metric-observation-mark");
  const toggle = element("summary", "", "metric-observation-toggle");
  toggle.id = `${id}-observation`;
  if (warning) toggle.dataset.warning = "";
  toggle.title = description;
  const namespace = "http://www.w3.org/2000/svg";
  const icon = document.createElementNS(namespace, "svg");
  icon.classList.add("app-icon");
  icon.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(namespace, "use");
  use.setAttribute("href", warning ? "#icon-alert-triangle" : "#icon-chevron-down");
  icon.append(use);
  toggle.append(icon, element("span", warning ? "観測の注意" : "観測の詳細", "visually-hidden"));
  hint.append(toggle, element("p", description, "metric-observation-detail"));
  return hint;
}

function observationTime(seconds) {
  return `観測時刻: ${Number.isFinite(seconds) ? displayTimeFromSeconds(seconds) : "不明"}`;
}

function unavailableUsageReason(expired) {
  return expired ? "リセット予定時刻を過ぎています。" : "使用率の値を取得できません。";
}

function keepOpenObservations(previous, next) {
  const open = new Set([...previous.querySelectorAll(".metric-observation-mark[open] summary")].map(node => node.id));
  for (const summary of next.querySelectorAll(".metric-observation-toggle")) {
    if (open.has(summary.id)) summary.parentElement.open = true;
  }
}

function quota(window, now, id, prediction, refreshFailed) {
  const row = element("article", "", "list-row metric-row");
  const title = quotaName(window);
  const elapsed = (now - window.resets_at + window.duration_seconds) / window.duration_seconds;
  const period = window.duration_seconds === 7 * DAY ? "週" : window.duration_seconds === 5 * 3600 ? "5時間" : "";
  const heading = element("h5", window.window_id === "seven_day_overage_included" ? title : period || title);
  heading.setAttribute('aria-label', title);
  heading.id = id;
  heading.tabIndex = -1;
  row.append(heading);
  const fraction = window.used_percent;
  const expired = prediction.kind === "expired";
  const measured = Number.isFinite(fraction) && !expired;
  const observed = window.usage_observed_at ?? window.observed_at;
  const older = Number.isFinite(observed) && now - observed >= 3600;
  const stale = measured && (older || refreshFailed || observed !== window.observed_at || !Number.isFinite(observed));
  const reading = element("div", "", "metric-reading");
  if (measured) {
    reading.append(element("span", `使用率 ${fraction}%`, stale ? "metric-snapshot-value" : "metric-value"));
    if (stale) {
      row.dataset.stale = "";
      const reason = refreshFailed ? "最新の使用率を取得できません。" :
        older ? "使用率の観測は1時間以上前です。" :
          observed !== window.observed_at ? "使用率は前回の観測の値です。" : "使用率がいつの値かを確認できません。";
      reading.append(observationMark(id, `${reason}${observationTime(observed)}`));
    }
  } else {
    reading.append(element("span", "使用率不明", "metric-unavailable"));
    const reason = unavailableUsageReason(expired);
    reading.append(observationMark(id, `${reason}${observationTime(observed)}`));
  }
  row.append(reading);
  const bar = element("div", "", "metric-track");
  if (measured) bar.append(usageProgress(title, fraction, stale, ["reached", "exhausted"].includes(prediction.kind)));
  const segments = window.duration_seconds === 7 * DAY ? 7 : window.duration_seconds === 5 * 3600 ? 5 : 0;
  for (let index = 1; index < segments; index += 1) {
    const tick = element("span", "", "metric-tick");
    tick.style.insetInlineStart = `${100 * index / segments}%`;
    tick.setAttribute("aria-hidden", "true");
    bar.append(tick);
  }
  const hasElapsed = Number.isFinite(window.resets_at) && Number.isFinite(elapsed) && elapsed >= 0 && elapsed < 1;
  if (hasElapsed) {
    const marker = element("span", `期間の経過 ${Math.round(100 * elapsed)}%`, "metric-marker");
    const offset = `${100 * elapsed}%`;
    bar.style.setProperty("--metric-marker-position", offset);
    const needle = element("span", "", "metric-needle");
    needle.setAttribute("aria-hidden", "true");
    bar.append(needle, marker);
  }
  if (measured || hasElapsed) {
    row.append(bar);
    if (segments) row.append(element("p", segments === 7 ? "1目盛り＝1日" : "1目盛り＝1時間", "secondary-text metric-scale"));
  }
  values(row, [
    [expired ? "前回のリセット予定" : "次回リセット", resetTime(window.resets_at, now)],
  ]);
  const forecastLabel = forecastText(prediction);
  if (forecastLabel) {
    const estimated = ["exhausted", "sufficient"].includes(prediction.kind);
    const warning = ["reached", "exhausted"].includes(prediction.kind);
    const oldRejection = window.rejected && (refreshFailed || now - window.observed_at >= 3600);
    const oldLimit = prediction.kind === "reached" && (window.rejected ? oldRejection : stale);
    const basis = (estimated && stale) || oldLimit ? "前回の観測: " : "";
    const forecastNote = element("p", basis + forecastLabel, warning ? "metric-warning" : "");
    if (warning) {
      forecastNote.id = `${id}-forecast`;
      forecastNote.tabIndex = -1;
    }
    row.append(forecastNote);
  }
  return row;
}

function jumpTo(label, id) {
  const button = element("button", label, "button-text");
  button.type = "button";
  button.dataset.metricJump = id;
  button.addEventListener("click", () => {
    const target = document.getElementById(id);
    target?.focus({preventScroll: true});
    target?.scrollIntoView({block: "center"});
  });
  return button;
}

function describeAttention(items, windows, settled) {
  if (!overview || !attention) return;
  const message = items.length ? `${items.length}件` : !settled ? "" : windows.length ?
    "上限に達した枠や、リセット前に上限に達する見込みの枠はありません。" : "表示できる利用枠の観測はありません。";
  overview.hidden = !message;
  if (overview.textContent !== message) overview.textContent = message;
  const focused = attention.contains(document.activeElement) ? document.activeElement : null;
  const oldTarget = focused?.dataset.metricJump;
  attention.replaceChildren(...items);
  attention.hidden = !items.length;
  if (oldTarget) {
    const target = [...attention.querySelectorAll("button")].find(button => button.dataset.metricJump === oldTarget);
    (target ?? (refreshButton.disabled ? document.getElementById(oldTarget) : refreshButton))?.focus({preventScroll: true});
  }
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
      `現在: ${setting.enabled ? "有効" : "無効"}。`;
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
        setDisplayedReadError("usage", "refresh", updated.observation_error, () => update(false), () => updateProviders(true));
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

function render(payload, reportFailure = false) {
  const now = Date.now() / 1000;
  const url = {
    claude: "https://claude.ai/settings/usage?from=cc_cli_limit_message",
    codex: "https://chatgpt.com/settings/usage?tab=overview",
  };
  const body = document.createDocumentFragment();
  const items = [];
  const addIssue = (label, id, description, priority) => {
    const item = element("li");
    item.append(jumpTo(label, id), element("span", description));
    items.push({item, priority});
  };
  for (const engine of providers) {
    const name = providerNames[engine];
    const section = element("section", "", "metric-section");
    const metadata = payload.metadata[engine] ?? {};
    const provider = element("header", "", "metric-provider");
    const heading = element("h3", name, "section-heading");
    heading.id = `usage-${engine}`;
    heading.tabIndex = -1;
    provider.append(heading, link("公式の利用状況を開く", url[engine]));
    section.append(provider);
    const rows = payload.windows.filter(window => window.engine === engine);
    const failed = payload.refresh_failures?.some(message => message.startsWith(name + ":"));
    const refreshUnavailable = reportFailure && (failed || !payload.refresh_failures?.length);
    const settled = (refreshed || payload.last_refresh_at) && !failed && !refreshUnavailable;
    if (failed && reportFailure) addIssue(name, heading.id, "最新の利用枠を取得できません。", 0);
    values(section, [["プラン", metadata.contract || (settled ? "未取得" : null)]]);
    if (engine === "claude" && payload.claude_quota_guard) {
      const guard = payload.claude_quota_guard;
      const summary = `設定=${guard.enabled ? "有効" : "無効"}、閾値=${guard.threshold}%、見込み=${guard.forecast}` +
        (guard.blocked ? "（現在停止中）" : "");
      values(section, [["週次のペース保護", summary]]);
    }
    if (rows.length === 0 && settled) section.append(element("p", "利用枠の観測はありません。"));
    if (rows.length === 0 && refreshUnavailable) section.append(element("p", "利用枠は未取得です。", "secondary-text"));
    const groups = new Map();
    for (const window of rows) {
      const scope = quotaScope(window);
      if (!groups.has(scope)) {
        const group = element("section");
        group.append(element("h4", scope));
        groups.set(scope, group);
        section.append(group);
      }
      const id = `usage-${engine}-quota-${encodeURIComponent(JSON.stringify([window.window_id, window.scope]))}`;
      const prediction = predictionFor(window, now);
      groups.get(scope).append(quota(window, now, id, prediction, refreshUnavailable));
      if (["reached", "exhausted", "expired", "missing"].includes(prediction.kind) || window.severity === "warning") {
        const description = prediction.kind === "reached" ? "上限の状態を確認" :
          prediction.kind === "exhausted" ? "上限到達の予測を確認" :
            prediction.kind === "expired" ? "要再取得" :
              window.severity === "warning" ? "提供元の警告あり" : "見込みに必要な値が未取得";
        const priority = prediction.kind === "reached" ? 0 : prediction.kind === "exhausted" ? 1 : 2;
        const target = ["reached", "exhausted"].includes(prediction.kind) ? `${id}-forecast` : id;
        addIssue(`${name} · ${quotaName(window)}`, target, description, priority);
      }
    }
    const recovery = element("div", "", "metric-recovery");
    const recoveryHeading = element("h4", "リセット権", "section-heading");
    recoveryHeading.id = `usage-${engine}-recovery`;
    recoveryHeading.tabIndex = -1;
    recovery.append(recoveryHeading);
    if (engine === "claude") {
      for (const right of payload.claude_inventory) {
        const name = claudeResetScopeName(right.scope, payload.windows);
        recovery.append(element("p", `${name} · ${right.count}回 · ${displayTimeFromSeconds(Date.parse(right.until) / 1000)}まで`));
      }
    } else if (settled || Object.keys(metadata).length) {
      const available = metadata.reset_available_count;
      values(recovery, [["在庫", available == null ? "未取得" : `${available}回`]]);
      for (const right of metadata.reset_credit_details ?? []) {
        const kind = namedStatus(right.resetType, {codexRateLimits: "Codexの利用枠"});
        const state = namedStatus(right.status, {used: "使用済み", available: "利用可能"});
        recovery.append(element("p", `${kind} · ${state}`));
      }
    } else if (refreshUnavailable) recovery.append(element("p", "在庫は未取得です。", "secondary-text"));
    if (engine === "claude") {
      renderResetSetting(recovery, engine, payload.reset_settings?.[engine]);
    }
    section.append(recovery);
    body.append(section);
  }
  const active = document.activeElement;
  const activeSubmit = view.contains(active) && active.matches('button[type="submit"]') ? active.getBoundingClientRect() : null;
  const wasVisibleSubmit = activeSubmit && activeSubmit.bottom > 0 && activeSubmit.top < window.innerHeight;
  let focusTarget;
  if (view.contains(active) && active.id) {
    focusTarget = [...body.querySelectorAll("[id]")].find(node => node.id === active.id);
    if (!focusTarget && active.classList.contains("metric-observation-toggle")) {
      focusTarget = body.querySelector(`[id="${active.id.replace(/-observation$/, "")}"]`);
    }
  }
  if (!focusTarget && view.contains(active) && active.tagName === "A") {
    focusTarget = [...body.querySelectorAll("a")].find(link => link.href === active.href);
  }
  keepOpenObservations(view, body);
  for (const child of [...view.children]) {
    if (child !== antigravity) child.remove();
  }
  antigravity.before(body);
  if (focusTarget) {
    focusTarget.focus({preventScroll: true});
    if (wasVisibleSubmit) focusTarget.scrollIntoView({block: "nearest"});
  }
  describeAttention(items.sort((a, b) => a.priority - b.priority).map(({item}) => item), payload.windows, refreshed || payload.last_refresh_at);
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

  refreshButton.disabled = true;
  refreshButton.setAttribute("aria-busy", "true");
  const loading = document.getElementById("usage-loading");
  loading.hidden = Boolean(data);
  if (overview && !data) overview.hidden = true;
  let displayedFailure = false;
  try {
    for (const delay of [0, 1500]) {
      if (delay) await new Promise(resolve => setTimeout(resolve, delay));
      try {
        if (!data) {
          data = await request("/api/usage");
          render(data);
          loading.hidden = data.windows.length > 0 || Boolean(data.last_refresh_at);
          if (!force && data.refresh_due === false) {
            refreshButton.hidden = false;
            recordUpdateSuccess("usage", "refresh");
            return;
          }
        }
        data = await request("/api/usage/refresh", {force: force && !delay});
        refreshed = true;
        const failed = Boolean(data.refresh_failures?.length);
        displayedFailure = Boolean(delay) && failed;
        render(data, displayedFailure);
        if (!failed) {
          refreshButton.hidden = false;
          refreshButton.disabled = false;
          recordUpdateSuccess("usage", "refresh");
          return;
        }
      } catch {
        // pyfltr: allow-comment 前回の値は次の取得が成功するまで表示する。
      }
    }
    if (data) {
      if (!displayedFailure) render(data, true);
    } else if (overview) {
      overview.textContent = "利用枠は未取得です。";
      overview.hidden = false;
    }
    refreshButton.hidden = true;
    setDisplayedReadError("usage", "refresh", "利用枠を取得できません。", () => update(false), () => updateProviders(true));
  } finally {
    pending = false;
    refreshButton.disabled = false;
    refreshButton.removeAttribute("aria-busy");
    loading.hidden = true;
  }
}

async function updateAntigravity(force) {
  if (antigravityPending) return;
  antigravityPending = true;
  if (!antigravity.hidden) {
    antigravityLoading.hidden = false;
    antigravityRefreshScope.textContent = "再取得の対象: Claude、Codex";
    antigravityRefreshScope.hidden = false;
    antigravityStatus.textContent = `前回の観測: ${displayTimeFromSeconds(antigravityData?.observed_at)}`;
  }
  try {
    const result = await request("/api/usage/antigravity", {force});
    renderAntigravity(result, result.stale);
    antigravityData = result;
  } catch {
    if (antigravityData) renderAntigravity(antigravityData, true);
  } finally {
    antigravityPending = false;
    antigravityLoading.hidden = true;
    antigravityRefreshScope.hidden = true;
    antigravityRefreshScope.textContent = "";
  }
}

function renderAntigravity(result, stale) {
  const now = Date.now() / 1000;
  const groups = new Map();
  for (const window of result.windows) {
    if (!groups.has(window.group)) groups.set(window.group, []);
    groups.get(window.group).push(window);
  }
  const content = document.createDocumentFragment();
  const isWeekly = window => /^(?:Weekly Remaining|Weekly Limit Remaining)$/.test(window.name);
  for (const [name, windows] of groups) {
    const group = element("section");
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", name);
    group.append(element("h4", name));
    const titles = new Map();
    for (const window of windows.slice().sort((left, right) => Number(isWeekly(right)) - Number(isWeekly(left)))) {
      const row = element("article", "", "list-row metric-row");
      const title = isWeekly(window) ? "週" : window.name;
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
        if (stale) row.dataset.stale = "";
        const reading = element("p", `${stale ? "前回の" : ""}使用率 ${percent.format(1 - window.remaining_fraction)}`,
          stale ? "metric-snapshot-value" : "metric-value");
        const bar = element("div", "", "metric-track");
        bar.append(usageProgress(`${name}・${title}`, 100 * (1 - window.remaining_fraction), stale, false));
        row.append(reading, bar);
      } else {
        const reading = element("div", "", "metric-reading");
        reading.append(element("span", "使用率不明", "metric-unavailable"));
        const reason = unavailableUsageReason(expired);
        reading.append(observationMark(id, reason + observationTime(result.observed_at)));
        row.append(reading);
      }
      values(row, [[expired ? "前回のリセット予定" : "次回リセット", resetTime(window.resets_at, now)]]);
      group.append(row);
    }
    content.append(group);
  }
  const active = document.activeElement;
  const activeId = antigravityWindows.contains(active) ? active.id : "";
  keepOpenObservations(antigravityWindows, content);
  antigravityWindows.replaceChildren(content);
  if (activeId) {
    const target = document.getElementById(activeId) ??
      document.getElementById(activeId.replace(/-observation$/, ""));
    target?.focus({preventScroll: true});
  }
  antigravity.hidden = !groups.size;
  const reason = stale ? "最新の利用枠を取得できません。" : "";
  antigravityStatus.textContent = reason ? `前回の観測。${reason}${observationTime(result.observed_at)}` : "";
  const mark = observationMark("usage-antigravity-heading", reason + observationTime(result.observed_at), stale);
  mark.open = antigravityObservation.firstElementChild?.open ?? false;
  const keepFocus = antigravityObservation.contains(document.activeElement);
  antigravityObservation.replaceChildren(mark);
  if (keepFocus) mark.firstElementChild.focus({preventScroll: true});
}

function updateProviders(force) {
  void update(force);
  void updateAntigravity(force);
}

function visibility() {
  clearInterval(timer);
  if (document.hidden) return;
  updateProviders(false);
  timer = setInterval(() => updateProviders(false), 300000);
}

registerScreen("usage", {init: () => {
  refreshButton.addEventListener("click", () => updateProviders(true));
  document.addEventListener("visibilitychange", visibility);
  visibility();
}});
