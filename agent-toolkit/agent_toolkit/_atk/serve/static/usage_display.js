import {formatDisplayTime} from "./common.js";

export const DAY = 86400;

export function displayTimeFromSeconds(seconds) {
  return Number.isFinite(seconds) ? formatDisplayTime(seconds * 1000, {weekday: true}) : "不明";
}

function nonEmptyText(value) {
  return typeof value === "string" ? value.trim() : "";
}

function claudeScopedTarget(scope) {
  if (scope === "model:opus") return "Opus";
  if (scope === "model:sonnet") return "Sonnet";
  try {
    const target = JSON.parse(scope);
    const model = nonEmptyText(target?.model?.display_name) || nonEmptyText(target?.model?.id);
    const surface = nonEmptyText(target?.surface) || nonEmptyText(target?.surface?.display_name);
    if (surface) return `${model || "モデル不明"}（${surface}）`;
    if (model) return model;
  } catch {
    return "対象不明";
  }
  return "対象不明";
}

export function quotaScope(window) {
  if (window.engine === "codex") {
    return window.limit_name && window.limit_name !== window.window_id ? window.limit_name : "全体";
  }
  if (window.window_id === "weekly_scoped") return claudeScopedTarget(window.scope);
  return window.window_id === "session" || window.window_id === "weekly_all" ||
    window.window_id === "seven_day_overage_included" ? "全体" : window.window_id;
}

function codexSlot(kind) {
  return {primary: "第1枠", secondary: "第2枠"}[kind?.replace(/^codex:/, "")];
}

export function quotaPeriod(seconds) {
  return seconds === 5 * 3600 ? "5時間" : seconds === 7 * DAY ? "週" : "";
}

function quotaDurationLabel(seconds) {
  const named = quotaPeriod(seconds);
  if (named) return named;
  if (!Number.isSafeInteger(seconds) || seconds <= 0) return "期間不明";
  if (seconds % 3600 === 0) return `${seconds / 3600}時間`;
  if (seconds % 60 === 0) return `${seconds / 60}分`;
  return `${seconds}秒`;
}

export function quotaRowTitle(window, sharedPeriod) {
  if (window.window_id === "seven_day_overage_included") return quotaName(window);
  const period = quotaDurationLabel(window.duration_seconds);
  if (!sharedPeriod) return period;
  const slot = window.engine === "codex" ? codexSlot(window.window_id) : "";
  return `${period} · ${slot || window.window_id}`;
}

export function quotaName(window) {
  const {window_id: kind, scope, duration_seconds: seconds, limit_name: name} = window;
  if (window.engine === "claude" && kind === "seven_day_overage_included") return "週の利用枠（追加利用分を含む）";
  const period = quotaPeriod(seconds);
  let target = kind;
  if (window.engine === "codex") {
    const label = codexSlot(kind);
    target = name && name !== kind ? name : label || kind;
  }
  else if (kind === "session" || kind === "weekly_all") target = "全体";
  else if (kind === "weekly_scoped") target = claudeScopedTarget(scope);
  return [period, target || kind].filter(Boolean).join(" · ");
}

export function claudeResetScopeName(scope, windows) {
  if (scope === "all") return "全体";
  const observed = windows.find(window => window.engine === "claude" && window.aliases?.includes(scope));
  if (observed) return quotaName(observed);
  if (scope === "weekly_all") return "週 · 全体";
  if (scope.trimStart().startsWith("{") || scope === "model:opus" || scope === "model:sonnet") {
    return quotaName({engine: "claude", window_id: "weekly_scoped", scope, duration_seconds: 7 * DAY});
  }
  return scope;
}

export function forecast(window, now = Date.now() / 1000) {
  const reset = window?.resets_at;
  const percent = window?.used_percent;
  if (window?.rejected || percent >= 100) return {kind: "reached", at: now};
  if (Number.isFinite(reset) && reset <= now) return {kind: "expired"};
  const duration = window?.duration_seconds;
  if (!Number.isFinite(percent) || !Number.isFinite(reset) || !(duration > 0)) return {kind: "missing"};
  if (percent === 0) return {kind: "zero"};
  const start = reset - duration;
  const sample = window.usage_observed_at ?? window.observed_at;
  const elapsed = sample - start;
  if (!Number.isFinite(elapsed) || elapsed < duration * 0.01 || elapsed > duration) return {kind: "early"};
  const at = start + elapsed * 100 / percent;
  return at < reset ? {kind: "exhausted", at} : {kind: "sufficient", percent: Math.round(percent * duration / elapsed)};
}
