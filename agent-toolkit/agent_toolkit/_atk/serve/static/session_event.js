import {decorateWiReferences} from "./wi_reference.js";

// セッション画面とprocess-loop画面が共有する、記録の1件（発話・操作）の描画。  // pyfltr: allow-comment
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

// scope: 開いた操作の本文を1つに保つ範囲。link: {href, allEvents}。renderResult: 整形した本文の後に入れ子で置く結果を返す。  // pyfltr: allow-comment
export function renderSessionEvent(event, index, {formatTime, scope, linked = false, link = null, nested = false, renderResult = null, openInitialWork = true}) {
  const block = document.createElement("details");
  block.className = `event kind-${event.kind}`;
  if (linked) block.classList.add("event-linked");
  block.dataset.eventIndex = String(index);
  if (event.line != null) {
    block.dataset.recordLine = String(event.line);
    block.dataset.recordOrdinal = String(event.ordinal);
  }
  block.open = event.kind === "user_report" || (openInitialWork && event.initial_work === true) || event.kind === "user" || event.kind === "assistant";
  if (!block.open) {
    block.dataset.exclusiveEvent = "true";
  }

  const summary = document.createElement("summary");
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
  if (event.timestamp) {
    const full = formatTime(event.timestamp);
    const clock = full.match(/\b\d{2}:\d{2}/)?.[0];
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
    anchor.className = "event-link";
    anchor.href = link.href;
    if (link.allEvents) {
      anchor.textContent = "全イベントで開く";
    } else {
      anchor.classList.add("browse-icon-action");
      anchor.dataset.tooltip = "この発話を開く";
      anchor.setAttribute("aria-label", "この発話を開く");
      anchor.innerHTML = '<svg class="app-icon" aria-hidden="true"><use href="#icon-link"></use></svg><span class="event-link-caption">開く</span>';
    }
    summary.append(anchor);
  }
  block.append(summary);

  // アシスタントの発言はサーバーが生HTMLを無効にして整形したHTMLを持ち、本文の装飾で表示する。  // pyfltr: allow-comment
  // 他の種別はツールの入出力や挿入本文の記号をそのまま読めるよう、等幅の`<pre>`で表示する。  // pyfltr: allow-comment
  if (typeof event.html === "string") {
    const formatted = document.createElement("div");
    formatted.className = "markdown-body event-markdown";
    formatted.innerHTML = event.html;
    block.append(formatted);
    decorateWiReferences(formatted);
    const result = renderResult?.();
    if (result) block.append(result);
    return block;
  }
  const body = document.createElement("pre");
  if (typeof event.text === "string" && event.text !== "") {
    const message = event.initial_work && event.kind === "injected" ?
      event.text.trim().match(/^<atk-auto\b[^>]*>([\s\S]*)<\/atk-auto>$/u) : null;
    body.textContent = message && !message[1].includes("<atk-auto") ? message[1].trim() : event.text;
    if (body.textContent !== event.text) {
      const payload = document.createElement("details");
      payload.className = "event-payload";
      const label = document.createElement("summary");
      label.textContent = "配送時の原文";
      const source = document.createElement("pre");
      source.textContent = event.text;
      payload.append(label, source);
      block.append(body, payload);
      decorateWiReferences(body);
      decorateWiReferences(source);
      return block;
    }
  } else if (event.detail !== null && event.detail !== undefined) {
    body.textContent = JSON.stringify(event.detail, null, 2);
  }
  block.append(body);
  decorateWiReferences(body);
  return block;
}
