import {formatDisplayTime, textWithIdentifiers} from "./common.js";

export const percent = new Intl.NumberFormat("ja-JP", {style: "percent", maximumFractionDigits: 0});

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
  if (seconds >= 2 * DAY && seconds % DAY === 0) return `${seconds / DAY}日`;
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

// pyfltr: allow-comment 見込みは窓の開始からの平均で計算し、サーバーの`usage_forecast.forecast`と同じ値から同じ結果を出す。旧版の端末が添える直近の速度の見込み（window.forecast）は使わない。
export function forecast(window, now = Date.now() / 1000) {
  const reset = window?.resets_at;
  const percent = window?.used_percent;
  if (Number.isFinite(reset) && reset <= now) return {kind: "expired"};
  if (window?.rejected || percent >= 100) return {kind: "reached", at: now};
  const duration = window?.duration_seconds;
  if (!Number.isFinite(percent) || !Number.isFinite(reset) || !(duration > 0)) return {kind: "missing"};
  if (percent === 0) return {kind: "zero"};
  const start = reset - duration;
  const sample = window.usage_observed_at ?? window.observed_at;
  if (!Number.isFinite(sample)) return {kind: "missing"};
  const elapsed = sample - start;
  if (!Number.isFinite(elapsed) || elapsed < duration * 0.01 || elapsed > duration) return {kind: "early"};
  const at = start + elapsed * 100 / percent;
  return at < reset ? {kind: "exhausted", at} : {kind: "sufficient", percent: Math.round(percent * duration / elapsed)};
}

// pyfltr: allow-comment サブスクリプションと従量課金の行が共有する、使用率の帯・期間・見込みの描画。
export function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

// pyfltr: allow-comment 利用枠の1行（枠・端末ごと）。見出し・棒・値・見込みを詰めて積み、行の上下の余白と区切りの線を持つ。
export function meterRow(className = "") {
  const row = element("article", "", `list-row metric-row ui-row ui-stack ${className}`.trim());
  row.dataset.density = "compact";
  return row;
}

export function values(parent, pairs) {
  const list = element("dl", "", "metric-details ui-meta");
  list.dataset.layout = "inline-items";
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

function remaining(seconds) {
  const hours = Math.max(0, Math.floor(seconds / 3600));
  const days = Math.floor(hours / 24);
  if (!hours) return "1時間未満";
  return (days ? `${days}日` : "") + (hours % 24 ? `${hours % 24}時間` : "") + "後";
}

export function resetTime(seconds, now) {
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

function usageProgress(title, fraction, warned) {
  const progress = element("progress");
  progress.max = 100;
  progress.value = fraction;
  progress.setAttribute("aria-label", `${title}の使用率`);
  progress.title = `使用率 ${percent.format(fraction / 100)}`;
  if (warned) progress.dataset.warning = "";
  return progress;
}

const SVG = "http://www.w3.org/2000/svg";

function scaleElement(className, hidden = true) {
  const svg = document.createElementNS(SVG, "svg");
  svg.classList.add(className);
  if (hidden) svg.setAttribute("aria-hidden", "true");
  return svg;
}

function scaleLine(className, x) {
  const line = document.createElementNS(SVG, "line");
  line.classList.add(className);
  for (const [name, value] of [["x1", x], ["x2", x], ["y1", "0"], ["y2", "100%"]]) line.setAttribute(name, value);
  return line;
}

export function windowTrack(row, title, fraction, duration, resetAt, now, reached = false) {
  const elapsed = (now - resetAt + duration) / duration;
  const hasElapsed = Number.isFinite(resetAt) && elapsed >= 0 && elapsed < 1;
  if (!Number.isFinite(fraction) && !hasElapsed) return;
  const track = element("div", "", "metric-track ui-stack");
  track.dataset.density = "tight";
  const bar = element("div", "", "metric-bar");
  if (Number.isFinite(fraction)) bar.append(usageProgress(title, fraction, reached));
  const segments = duration === 7 * DAY ? 7 : duration === 5 * 3600 ? 5 : 0;
  if (segments === 5) track.dataset.period = "five-hour";
  if (segments) {
    const ticks = scaleElement("metric-ticks");
    for (let index = 1; index < segments; index += 1) ticks.append(scaleLine("metric-tick", `${100 * index / segments}%`));
    bar.append(ticks);
  }
  if (hasElapsed) {
    // pyfltr: allow-comment 経過位置は0.1%刻みへ丸め、同データ再描画でisEqualNodeがDOM差し替えを抑えられるようにする。
    const position = Math.round(1000 * elapsed) / 10;
    const needle = scaleElement("metric-needle-scale");
    needle.append(scaleLine("metric-needle", `${position}%`));
    // pyfltr: allow-comment 経過の文は棒の両端に近い間は端へ揃え、棒の幅からはみ出させない。
    const label = scaleElement("metric-marker-scale", false);
    const text = document.createElementNS(SVG, "text");
    text.classList.add("metric-marker");
    text.setAttribute("x", `${position}%`);
    text.setAttribute("y", "80%");
    text.setAttribute("text-anchor", position < 30 ? "start" : position > 70 ? "end" : "middle");
    text.textContent = `期間の経過 ${Math.round(100 * elapsed)}%`;
    label.append(text);
    bar.append(needle);
    track.append(label);
  }
  track.append(bar);
  row.append(track);
}

// pyfltr: allow-comment 枠の名前を主に、使用率は同じ行の補助の文字に下げる。値はバーのツールチップと読み上げでも得られる。
export function rowHead(heading, percentText) {
  const head = element("div", "", "metric-row-head ui-split");
  head.dataset.align = "baseline";
  head.append(heading);
  if (percentText) head.append(element("span", percentText, "metric-percent"));
  return head;
}

export function warned(prediction) {
  return ["reached", "exhausted"].includes(prediction.kind);
}

export function appendForecast(row, id, prediction, measured) {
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
