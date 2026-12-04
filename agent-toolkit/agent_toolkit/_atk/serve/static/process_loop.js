import {BASE_PATH, formatDisplayTime, recordUpdateSuccess, recoverRead, setDisplayedReadError} from "./common.js";
import {registerScreen} from "./shell.js";

const screen = "process-loop";
const statusLine = document.getElementById("process-loop-status");
const summaryLine = document.getElementById("process-loop-summary");
const abortButton = document.getElementById("process-loop-abort");
const escalationList = document.getElementById("process-loop-escalations");
const errorLine = document.getElementById("process-loop-error");
const general = document.getElementById("process-loop-general");
const reportList = document.getElementById("process-loop-reports");
const moreButton = document.getElementById("process-loop-more");
const PAGE = 20;
const modeLabels = {running: "巡回中", draining: "中断の要求により停止を待っている", stopped: "停止"};
const kindLabels = {periodic: "進捗報告", escalation: "判断を求めている", stopped: "停止の報告"};
const actionLabels = {
  set_priority: "優先度の変更",
  submit_wi: "WIの起票",
  pause_selection: "選定の停止",
  resume_selection: "選定の再開",
  set_capacity_cap: "並行レーン数の上限",
  pause_lane: "レーンの一時停止",
  resume_lane: "レーンの再開",
  abandon_lane: "レーンの打ち切り",
  message_lane: "レーンへの連絡",
  abort: "中断",
};
const statusLabels = {handled: ["処置済み", "success"], rejected: ["却下", "rejected"], failed: ["処置できなかった", "rejected"]};
const articles = new Map();
const reports = new Map();
let olderCursor = null;
let olderLoaded = false;
let comments = {general: [], reports: {}};
let mode = null;
let timer;
let pending = false;
let focusedOnce = false;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function chip(text, state) {
  const node = element("span", "status-chip", text);
  if (state) node.dataset.state = state;
  return node;
}

function clock(seconds) {
  return formatDisplayTime(seconds * 1000);
}

function elapsed(seconds) {
  const minutes = Math.max(0, Math.floor((Date.now() / 1000 - seconds) / 60));
  return minutes < 1 ? "1分未満" : minutes < 60 ? `${minutes}分` : `${Math.floor(minutes / 60)}時間${minutes % 60}分`;
}

async function getJson(url) {
  const response = await recoverRead(screen, BASE_PATH + url);
  if (!response.ok) throw new Error(`取得に失敗しました（HTTP ${response.status}）。`);
  return response.json();
}

function clientKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
}

async function send(payload) {
  const response = await fetch(BASE_PATH + "/api/process-loop/requests", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error([data.error, data.next_action].filter(Boolean).join("。") || `送信に失敗しました（HTTP ${response.status}）。`);
  return data;
}

function renderState(data) {
  const state = data.state;
  if (!data.recorded) {
    statusLine.replaceChildren(chip("記録なし"), " 統括はまだ起動していない（atk wi process-loop runで起動する）");
  } else if (data.running) {
    statusLine.replaceChildren(chip("稼働中", "running"), ` 最後の周期 ${clock(data.cycle_at)}`);
  } else {
    const last = typeof data.cycle_at === "number" ? `最後の周期 ${clock(data.cycle_at)}` : "周期の記録が無い";
    statusLine.replaceChildren(chip("停止", "rejected"), ` ${last}。${Math.round(data.stale_seconds / 60)}分を超えて周期が無い`);
  }
  mode = data.running && state ? state.mode : null;
  abortButton.hidden = mode === null || mode === "stopped";
  abortButton.textContent = mode === "draining" ? "中断を取り消す" : "中断";
  if (!state) {
    summaryLine.textContent = "";
    escalationList.hidden = true;
    return;
  }
  const capacity = state.capacity.cap == null ? `${state.capacity.lanes}` : `${state.capacity.lanes}（上限${state.capacity.cap}）`;
  summaryLine.textContent = [
    modeLabels[state.mode] ?? state.mode,
    state.selection_paused ? "選定は停止中" : "選定は稼働中",
    `並行レーン数 ${capacity}（${state.capacity.reason}）`,
    `レーン${state.lanes.length}本`,
    `判断中${state.judgments}件`,
    `処置待ちのコメント${state.pending_requests}件`,
  ].join("、");
  escalationList.replaceChildren(...state.escalations.map(line => element(
    "li", "process-loop-escalation", `${line.lane_id ?? "全体"}: ${line.question}`,
  )));
  escalationList.hidden = !state.escalations.length;
}

function renderComment(item) {
  const {request, response, accepted} = item;
  const row = element("li", "process-loop-comment list-row");
  row.dataset.requestId = request.request_id;
  const meta = element("p", "process-loop-comment-meta secondary-text");
  const kind = request.kind === "comment" ? "コメント" : request.kind === "abort" ? "中断の操作" : "中断の取り消し";
  meta.append(`${kind} ${clock(request.at)}`);
  if (request.urgent) meta.append(" ", chip("急ぎ", "warning"));
  if (response) {
    const [label, state] = statusLabels[response.status] ?? [response.status];
    meta.append(" ", chip(label, state));
  } else {
    meta.append(" ", chip(accepted ? `処置待ち（経過${elapsed(request.at)}）` : "受付待ち", "processing"));
  }
  row.append(meta);
  if (request.body) row.append(element("p", "process-loop-comment-body", request.body));
  if (response) {
    const answer = element("div", "process-loop-response");
    answer.append(element("p", "", response.text));
    if (response.actions.length) {
      const list = element("ul", "process-loop-actions");
      for (const action of response.actions) {
        list.append(element("li", action.ok ? "" : "process-loop-action-failed",
          `${actionLabels[action.kind] ?? action.kind}: ${action.ok ? "適用した" : "適用できなかった"}（${action.detail}）`));
      }
      answer.append(list);
    }
    row.append(answer);
  }
  return row;
}

function commentForm(reportId, labelText) {
  const form = element("form", "process-loop-form");
  const id = `process-loop-input-${reportId ?? "general"}`;
  const label = element("label", "", labelText);
  label.htmlFor = id;
  const input = element("textarea", "process-loop-input");
  input.id = id;
  input.maxLength = 2000;
  input.required = true;
  input.placeholder = "例: lane-01は止めて、急ぎのWIを先に";
  const hint = element("p", "field-hint", "統括が数秒で受け取り、処置をこの下に返す。Ctrl+Enterでも送れる。");
  hint.id = `${id}-hint`;
  input.setAttribute("aria-describedby", hint.id);
  const urgent = element("label", "display-option");
  const box = element("input");
  box.type = "checkbox";
  urgent.append(box, "急ぎ（他の処置待ちより先に処置する）");
  const submit = element("button", "button-primary", "送信");
  submit.type = "submit";
  const result = element("p", "secondary-text process-loop-send-status");
  result.setAttribute("role", "status");
  const actions = element("div", "form-actions");
  actions.append(urgent, submit);
  form.append(label, hint, input, actions, result);
  let key = null;
  let sending = false;
  input.addEventListener("input", () => { key = null; });
  box.addEventListener("change", () => { key = null; });
  input.addEventListener("keydown", event => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (sending || !input.value.trim()) return;
    sending = true;
    key ??= clientKey();
    submit.disabled = true;
    result.textContent = "送信中…";
    try {
      await send({kind: "comment", report_id: reportId, body: input.value, urgent: box.checked, client_key: key});
      key = null;
      input.value = "";
      box.checked = false;
      result.textContent = "送信した。処置はこの報告のコメントに出る。";
      void refresh();
    } catch (cause) {
      result.textContent = cause.message;
    } finally {
      sending = false;
      submit.disabled = false;
    }
  });
  return form;
}

function commentBlock(container) {
  const list = element("ul", "process-loop-comments");
  list.setAttribute("role", "list");
  list.setAttribute("aria-label", "コメントと処置");
  container.append(list);
  return list;
}

function renderComments(list, comments) {
  const snapshot = JSON.stringify(comments);
  if (list.dataset.snapshot === snapshot) return;
  list.dataset.snapshot = snapshot;
  list.replaceChildren(...comments.map(renderComment));
  list.hidden = !comments.length;
}

function renderReportBody(body, report) {
  const lines = [];
  const counts = report.counts;
  const dl = element("dl", "process-loop-counts");
  for (const [label, value] of [
    ["統合", counts.integrated], ["閉じたWI", counts.closed_wis], ["レーン中のWI", counts.in_lanes],
    ["処理可能", counts.ready_in_queue], ["処理中", counts.processing_in_queue], ["滞留", counts.overdue],
  ]) {
    const pair = element("div");
    pair.append(element("dt", "", label), element("dd", "", String(value)));
    dl.append(pair);
  }
  lines.push(element("p", "process-loop-headline", report.headline), dl);
  if (report.lanes.length) {
    const table = element("table", "process-loop-lanes");
    const head = element("tr");
    for (const name of ["レーン", "リポジトリ", "相", "開始", "WI"]) head.append(element("th", "", name));
    table.append(element("thead"));
    table.tHead.append(head);
    const tbody = element("tbody");
    for (const lane of report.lanes) {
      const row = element("tr");
      for (const value of [lane.lane_id, lane.repo, lane.phase, clock(lane.since), lane.wis.join("、")]) row.append(element("td", "", value));
      tbody.append(row);
    }
    table.append(tbody);
    lines.push(table);
  }
  for (const [title, items, text] of [
    ["判断を求めている問い", report.escalations, line => `${line.lane_id ?? "全体"}: ${line.question}`],
    ["期間内の判断", report.decisions, line => `${line.kind}（${line.outcome}）: ${line.summary}`],
    ["お知らせ", report.notices, item => item.text],
    ["キューの問題", report.queue_problems, text => text],
  ]) {
    if (!items.length) continue;
    const list = element("ul", "process-loop-list");
    for (const item of items) list.append(element("li", "", text(item)));
    lines.push(element("h4", "process-loop-subheading", title), list);
  }
  body.replaceChildren(...lines);
}

function reportArticle(report) {
  const article = element("article", "process-loop-report");
  article.id = `report-${report.report_id}`;
  const header = element("header", "process-loop-report-header");
  const heading = element("h3", "section-heading", `${clock(report.at)} の${kindLabels[report.kind] ?? report.kind}`);
  heading.tabIndex = -1;
  header.append(heading, chip(report.kind === "periodic" ? "定期" : kindLabels[report.kind] ?? report.kind,
    report.kind === "escalation" ? "warning" : report.kind === "stopped" ? "rejected" : undefined));
  const body = element("div", "process-loop-report-body");
  const comments = commentBlock(article);
  article.prepend(header, body);
  article.append(commentForm(report.report_id, "この報告へのコメント"));
  return {article, body, comments, snapshot: null};
}

function renderReports() {
  if (!articles.size) reportList.replaceChildren();
  const ordered = [];
  const sorted = [...reports.values()].sort((a, b) => (a.report_id < b.report_id ? 1 : a.report_id > b.report_id ? -1 : 0));
  for (const report of sorted) {
    let entry = articles.get(report.report_id);
    if (!entry) {
      entry = reportArticle(report);
      articles.set(report.report_id, entry);
    }
    const snapshot = JSON.stringify(report);
    if (entry.snapshot !== snapshot) {
      renderReportBody(entry.body, report);
      entry.snapshot = snapshot;
    }
    renderComments(entry.comments, comments.reports[report.report_id] ?? []);
    ordered.push(entry.article);
  }
  ordered.forEach((article, index) => {
    if (reportList.children[index] !== article) reportList.insertBefore(article, reportList.children[index] ?? null);
  });
  if (!reports.size) reportList.replaceChildren(element("p", "empty-state", "進捗報告はまだ無い。"));
  renderComments(generalComments, comments.general);
  moreButton.hidden = !olderCursor;
  const target = new URL(location.href).searchParams.get("report");
  if (target && !focusedOnce && articles.has(target)) {
    focusedOnce = true;
    const heading = articles.get(target).article.querySelector("h3");
    heading.scrollIntoView({block: "start"});
    heading.focus({preventScroll: true});
  }
}

const generalComments = commentBlock(general);
general.append(commentForm(null, "全体へのコメント（特定の報告に依らない指示）"));

async function refresh() {
  clearTimeout(timer);
  if (pending) return;
  pending = true;
  try {
    const [state, first, latest] = await Promise.all([
      getJson("/api/process-loop/state"),
      getJson(`/api/process-loop/reports?limit=${PAGE}`),
      getJson("/api/process-loop/comments"),
    ]);
    for (const report of first.reports) reports.set(report.report_id, report);
    if (!olderLoaded) olderCursor = first.next_before;
    comments = latest;
    renderState(state);
    renderReports();
    errorLine.hidden = true;
    recordUpdateSuccess(screen, "state");
  } catch (cause) {
    setDisplayedReadError(screen, "state", cause.message, refresh);
  } finally {
    pending = false;
    const foreground = document.body.dataset.screen === screen && !document.hidden;
    timer = setTimeout(refresh, foreground ? 2000 : 30_000);
  }
}

abortButton.addEventListener("click", async () => {
  if (abortButton.disabled) return;
  abortButton.disabled = true;
  try {
    await send({kind: mode === "draining" ? "abort_cancel" : "abort", report_id: null, body: "", client_key: clientKey()});
    void refresh();
  } catch (cause) {
    errorLine.textContent = cause.message;
    errorLine.hidden = false;
  } finally {
    abortButton.disabled = false;
  }
});

moreButton.addEventListener("click", async () => {
  if (!olderCursor || moreButton.disabled) return;
  moreButton.disabled = true;
  try {
    const page = await getJson(`/api/process-loop/reports?before=${encodeURIComponent(olderCursor)}&limit=${PAGE}`);
    for (const report of page.reports) reports.set(report.report_id, report);
    olderCursor = page.next_before;
    olderLoaded = true;
    renderReports();
  } catch (cause) {
    errorLine.textContent = cause.message;
    errorLine.hidden = false;
  } finally {
    moreButton.disabled = false;
  }
});

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && document.body.dataset.screen === screen) void refresh();
});

function init() {
  if (general.dataset.initialized) return;
  general.dataset.initialized = "true";
  void refresh();
}
registerScreen(screen, {init});
