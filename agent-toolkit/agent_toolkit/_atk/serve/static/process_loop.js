import {BASE_PATH, formatDisplayTime, recordUpdateSuccess, recoverRead, setDisplayedReadError} from "./common.js";
import {registerScreen} from "./shell.js";

const screen = "process-loop";
const statusLine = document.getElementById("process-loop-status");
const summaryLine = document.getElementById("process-loop-summary");
const escalationList = document.getElementById("process-loop-escalations");
const errorLine = document.getElementById("process-loop-error");
const history = document.getElementById("process-loop-history");
const reportList = document.getElementById("process-loop-reports");
const moreButton = document.getElementById("process-loop-more");
const PAGE = 20;
const modeLabels = {running: "巡回中", draining: "中断の要求により停止を待っている", stopped: "停止"};
const kindLabels = {periodic: "進捗報告", escalation: "判断を求めている", stopped: "停止の報告"};
const actionLabels = {
  set_priority: "優先度の変更",
  pause_selection: "選定の停止",
  resume_selection: "選定の再開",
  set_capacity_cap: "並行レーン数の上限",
  pause_lane: "レーンの一時停止",
  resume_lane: "レーンの再開",
  abandon_lane: "レーンの打ち切り",
  message_lane: "レーンへの伝言",
};
const requestLabels = {abort: "中断", abort_cancel: "中断の取り消し", comment: "コメント（撤去済み）"};
const statusLabels = {handled: ["処置済み", "success"], rejected: ["却下", "rejected"], failed: ["処置できなかった", "rejected"]};
const articles = new Map();
const reports = new Map();
let olderCursor = null;
let olderLoaded = false;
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
    `処置待ちの要求${state.pending_requests}件`,
  ].join("、");
  escalationList.replaceChildren(...state.escalations.map(line => element(
    "li", "process-loop-escalation", `${line.lane_id ?? "全体"}: ${line.question}`,
  )));
  escalationList.hidden = !state.escalations.length;
}

function requestLabel(request) {
  if (request.kind !== "action") return requestLabels[request.kind] ?? request.kind;
  const target = request.action.lane_id ?? request.action.file;
  return [actionLabels[request.action.kind] ?? request.action.kind, target].filter(Boolean).join(" ");
}

function renderRequest(item) {
  const {request, response, accepted} = item;
  const row = element("li", "process-loop-request list-row");
  row.dataset.requestId = request.request_id;
  const meta = element("p", "process-loop-request-meta secondary-text");
  meta.append(`${requestLabel(request)} ${clock(request.at)}`);
  if (response) {
    const [label, state] = statusLabels[response.status] ?? [response.status];
    meta.append(" ", chip(label, state));
  } else {
    meta.append(" ", chip(accepted ? `処置待ち（経過${elapsed(request.at)}）` : "受付待ち", "processing"));
  }
  row.append(meta);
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

const historyList = element("ul", "process-loop-requests");
historyList.setAttribute("role", "list");
historyList.setAttribute("aria-label", "要求と処置");
const historyEmpty = element("p", "empty-state", "要求はまだ無い。");
history.append(historyList, historyEmpty);

function renderRequests(items) {
  const snapshot = JSON.stringify(items);
  if (historyList.dataset.snapshot === snapshot) return;
  historyList.dataset.snapshot = snapshot;
  historyList.replaceChildren(...items.map(renderRequest));
  historyList.hidden = !items.length;
  historyEmpty.hidden = Boolean(items.length);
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
  article.append(header, body);
  return {article, body, snapshot: null};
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
    ordered.push(entry.article);
  }
  ordered.forEach((article, index) => {
    if (reportList.children[index] !== article) reportList.insertBefore(article, reportList.children[index] ?? null);
  });
  if (!reports.size) reportList.replaceChildren(element("p", "empty-state", "進捗報告はまだ無い。"));
  moreButton.hidden = !olderCursor;
  const target = new URL(location.href).searchParams.get("report");
  if (target && !focusedOnce && articles.has(target)) {
    focusedOnce = true;
    const heading = articles.get(target).article.querySelector("h3");
    heading.scrollIntoView({block: "start"});
    heading.focus({preventScroll: true});
  }
}

async function refresh() {
  clearTimeout(timer);
  if (pending) return;
  pending = true;
  try {
    const [state, first, latest] = await Promise.all([
      getJson("/api/process-loop/state"),
      getJson(`/api/process-loop/reports?limit=${PAGE}`),
      getJson("/api/process-loop/requests"),
    ]);
    for (const report of first.reports) reports.set(report.report_id, report);
    if (!olderLoaded) olderCursor = first.next_before;
    renderState(state);
    renderReports();
    renderRequests(latest.requests);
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
  if (history.dataset.initialized) return;
  history.dataset.initialized = "true";
  void refresh();
}
registerScreen(screen, {init});
