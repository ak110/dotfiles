import {appIcon} from "./common.js";
import {decorateWiReferences} from "./wi_reference.js";

const KIND_LABELS = {
  user: "ユーザー",
  developer: "開発者",
  injected: "自動挿入",
  assistant: "アシスタント",
  thinking: "思考・要約",
  tool_call: "ツール呼び出し",
  tool_result: "ツール結果",
  compact_boundary: "コンテキスト圧縮",
};

function wrapEventReferenceText(value) {
  const text = document.createElement("span");
  text.className = "event-reference-text";
  text.textContent = value;
  return text;
}

function toolInputSummary(event) {
  let input = event.detail?.input;
  if (typeof input === "string") {
    try {
      input = JSON.parse(input);
    } catch (_) {
      return "";
    }
  }
  if (!input || typeof input !== "object" || Array.isArray(input)) return "";
  if (typeof input.command === "string") return input.command.split(/\r?\n/, 1)[0];
  if (typeof input.file_path === "string") return input.file_path;
  return Object.values(input).find((value) => typeof value === "string") || "";
}

export function placeSessionEvent(block, event, index, {linked = false, link = null} = {}) {
  block.classList.toggle("event-linked", linked);
  block.dataset.eventIndex = String(index);
  if (event.line != null) {
    block.dataset.recordLine = String(event.line);
    block.dataset.recordOrdinal = String(event.ordinal);
  }
  const anchor = block.querySelector(":scope > summary > .event-link");
  if (anchor) anchor.href = link.href;
}

export function renderSessionEvent(event, index, {formatTime, scope, linked = false, link = null, nested = false, renderResult = null, openInitialWork = true}) {
  const block = document.createElement("details");
  block.className = `event kind-${event.kind}`;
  placeSessionEvent(block, event, index, {linked});
  block.open = event.kind === "user_report" || (openInitialWork && event.initial_work === true) || event.kind === "user" || event.kind === "assistant";
  if (!block.open) {
    block.dataset.exclusiveEvent = "true";
  }

  const summary = document.createElement("summary");
  // ユーザーが試作で選んだ位置（20261222-215459-201.md）。 pyfltr: allow-comment(判断の理由)
  summary.dataset.marker = "end";
  const kind = document.createElement("span");
  kind.className = "event-kind status-chip";
  kind.dataset.state = ({user: "inbox", assistant: "success"})[event.kind] || "";
  const delivery = {delivered: "成功", unavailable: "非対応", rejected: "拒否", unknown: "不明"};
  if (event.kind === "user_report") {
    const recipient = document.createElement("span");
    recipient.className = "report-recipient";
    recipient.textContent = "ユーザーへの";
    kind.append(recipient, `報告（${delivery[event.delivery_status]}）`);
    kind.title = kind.textContent;
  } else kind.textContent = event.conversationLabel || KIND_LABELS[event.kind] || event.kind;
  const time = document.createElement("time");
  time.className = "event-time";
  const full = event.timestamp ? formatTime(event.timestamp) : "";
  const clock = full.match(/\b\d{2}:\d{2}/)?.[0];
  if (full) {
    const label = document.createElement("span");
    label.textContent = full;
    time.append(label);
    if (clock) {
      const short = document.createElement("span");
      short.className = "event-time-short";
      short.textContent = clock;
      time.append(short);
      time.title = full;
      time.setAttribute("aria-label", full);
    }
  }
  summary.append(kind, time);
  if (block.dataset.exclusiveEvent) {
    summary.addEventListener("click", event => {
      if (block.open || event.target.closest("a")) return;
      for (const other of scope.querySelectorAll('details[data-exclusive-event="true"]')) {
        if (other !== block) other.open = false;
      }
    });
  }
  if (event.name && event.kind !== "user_report") {
    const name = document.createElement("span");
    name.className = "event-name";
    if (event.kind === "tool_call") {
      const label = document.createElement("bdi");
      label.dir = "ltr";
      label.textContent = event.name;
      name.append(label);
    } else {
      name.textContent = event.name;
    }
    name.title = event.name;
    summary.append(name);
    decorateWiReferences(name, {wrapText: wrapEventReferenceText});
  }
  const preview = event.kind === "tool_call" ? toolInputSummary(event) :
    !block.open && !nested && (event.kind === "tool_result" || event.kind === "injected") ?
      (event.text?.trimStart().startsWith("<atk-auto") ? "自動で追加された情報" :
        event.text?.trim().split(/\r?\n/, 1)[0] || (event.detail || event.html ? "本文あり" : "本文なし")) : "";
  if (preview) {
    const excerpt = document.createElement("span");
    excerpt.className = "event-input-summary text-clip";
    excerpt.textContent = preview;
    excerpt.title = preview;
    summary.append(excerpt);
    decorateWiReferences(excerpt, {wrapText: wrapEventReferenceText});
  }
  if (link) {
    const anchor = document.createElement("a");
    anchor.className = "event-link button-icon";
    anchor.href = link.href;
    anchor.dataset.tooltip = "この発話を開く";
    anchor.setAttribute("aria-label", "この発話を開く");
    const caption = document.createElement("span");
    caption.className = "event-link-caption";
    caption.textContent = "開く";
    anchor.append(appIcon("link"), caption);
    summary.append(anchor);
  }
  block.append(summary);
  if (clock) {
    const date = document.createElement("p");
    date.className = "event-date";
    date.textContent = full.split(" ")[0];
    block.append(date);
  }

  if (typeof event.html === "string") {
    const formatted = document.createElement("div");
    formatted.className = "markdown-body event-markdown";
    formatted.dataset.density = "document";
    formatted.innerHTML = event.html;
    block.append(formatted);
    decorateWiReferences(formatted);
    const result = renderResult?.();
    if (result) block.append(result);
    return block;
  }
  const body = document.createElement("pre");
  if (typeof event.text === "string" && event.text !== "") {
    body.textContent = event.text;
  } else if (event.detail !== null && event.detail !== undefined) {
    body.textContent = JSON.stringify(event.detail, null, 2);
  }
  block.append(body);
  decorateWiReferences(body);
  return block;
}
