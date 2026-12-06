import {BASE_PATH, formatDisplayTime, recordUpdateSuccess, recoverRead, setDisplayedReadError} from "./common.js";
import {registerScreen} from "./shell.js";

const screen = "process-loop";
const statusLine = document.getElementById("process-loop-status");
const attention = document.getElementById("process-loop-attention");
const escalationList = document.getElementById("process-loop-escalations");
const laneList = document.getElementById("process-loop-lanes");
const laneEmpty = document.getElementById("process-loop-lanes-empty");
const errorLine = document.getElementById("process-loop-error");
const history = document.getElementById("process-loop-history");
const historyList = document.getElementById("process-loop-requests");
const reportList = document.getElementById("process-loop-reports");
const moreButton = document.getElementById("process-loop-more");
const PAGE = 20;
const kindLabels = {periodic: "定期報告", escalation: "判断の依頼", stopped: "停止"};
const actionLabels = {
  set_priority: "優先度の変更",
  pause_selection: "新しい着手の停止",
  resume_selection: "新しい着手の再開",
  set_capacity_cap: "同時に進める数の上限",
  pause_lane: "作業の一時停止",
  resume_lane: "作業の再開",
  abandon_lane: "作業の打ち切り",
  message_lane: "担当への伝言",
};
const requestLabels = {abort: "中断", abort_cancel: "中断の取り消し"};
const statusLabels = {handled: ["完了", "success"], rejected: ["却下", "rejected"], failed: ["失敗", "rejected"]};
const decisionKinds = {select: "着手するWIの選定", accept: "検収", escalate: "問題への対処"};
const decisionOutcomes = {
  accept: "合格", revise: "差し戻し", abandon: "打ち切り", escalate: "判断を依頼",
  retry: "再試行", abandon_lane: "打ち切り", ask_user: "判断を依頼", failed: "失敗",
};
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

function repoName(repo) {
  return repo.split("/").at(-1);
}

function laneSubject(lane) {
  return `${repoName(lane.repo)} ${lane.wis.join("、")}`;
}

async function getJson(url) {
  const response = await recoverRead(screen, BASE_PATH + url);
  if (!response.ok) throw new Error(`取得に失敗しました（HTTP ${response.status}）。`);
  return response.json();
}

function questionItems(escalations, lanes) {
  const byId = new Map(lanes.map(lane => [lane.lane_id, lane]));
  return escalations.map(line => {
    const lane = byId.get(line.lane_id);
    return element("li", "", lane ? `${laneSubject(lane)}: ${line.question}` : line.question);
  });
}

function renderState(data) {
  const state = data.state;
  if (!data.recorded) {
    statusLine.replaceChildren(chip("未起動"), " atk wi process-loop runで起動する");
  } else if (!data.running) {
    const last = typeof data.cycle_at === "number" ? ` ${clock(data.cycle_at)}から動きが無い` : "";
    statusLine.replaceChildren(chip("停止", "rejected"), last);
  } else {
    const note = state?.mode === "draining" ? " 中断の依頼により、進行中の作業の終了を待っている"
      : state?.selection_paused ? " 新しいWIの着手を止めている" : "";
    statusLine.replaceChildren(chip("稼働中", "running"), note);
  }
  const lanes = state?.lanes ?? [];
  const escalations = state?.escalations ?? [];
  escalationList.replaceChildren(...questionItems(escalations, lanes));
  attention.hidden = !escalations.length;
  laneList.replaceChildren(...lanes.map(lane => {
    const row = element("li", "process-loop-lane");
    row.title = lane.repo;
    row.append(element("p", "process-loop-lane-subject", laneSubject(lane)));
    const meta = element("p", "secondary-text");
    meta.append(chip(lane.phase_label, lane.phase === "escalated" ? "warning" : undefined), ` ${elapsed(lane.phase_since)}前から`);
    row.append(meta);
    return row;
  }));
  laneList.hidden = !lanes.length;
  laneEmpty.hidden = Boolean(lanes.length);
}

function requestLabel(request) {
  if (request.kind !== "action") return requestLabels[request.kind] ?? request.kind;
  return actionLabels[request.action.kind] ?? request.action.kind;
}

function renderRequest(item) {
  const {request, response, accepted} = item;
  const row = element("li", "process-loop-request");
  row.dataset.requestId = request.request_id;
  const meta = element("p", "process-loop-request-meta secondary-text");
  meta.append(`${requestLabel(request)} ${clock(request.at)}`);
  if (response) {
    const [label, state] = statusLabels[response.status] ?? [response.status];
    meta.append(" ", chip(label, state));
  } else {
    meta.append(" ", chip(accepted ? `対応中（${elapsed(request.at)}）` : "受付待ち", "processing"));
  }
  row.append(meta);
  if (response) {
    const answer = element("div", "process-loop-response");
    answer.append(element("p", "", response.text));
    for (const action of response.actions.filter(action => !action.ok)) {
      answer.append(element("p", "process-loop-action-failed", `${actionLabels[action.kind] ?? action.kind}ができなかった（${action.detail}）`));
    }
    row.append(answer);
  }
  return row;
}

function renderRequests(items) {
  const snapshot = JSON.stringify(items);
  if (historyList.dataset.snapshot === snapshot) return;
  historyList.dataset.snapshot = snapshot;
  historyList.replaceChildren(...items.map(renderRequest));
  history.hidden = !items.length;
}

function renderReportBody(body, report) {
  const lines = [];
  const counts = report.counts;
  const done = [["統合", counts.integrated], ["公開", counts.published], ["閉じたWI", counts.closed_wis]]
    .filter(([, value]) => value).map(([label, value]) => `${label}${value}件`);
  if (done.length) lines.push(element("p", "process-loop-headline", done.join("、")));
  if (report.queue_problems.length) {
    const list = element("ul", "process-loop-list");
    for (const text of report.queue_problems) list.append(element("li", "", text));
    lines.push(element("h4", "process-loop-subheading", "WIファイルの問題"), list);
  }
  const decisions = report.decisions.filter(line => line.outcome !== "stale");
  if (decisions.length || report.escalations.length) {
    const details = element("details", "process-loop-decisions");
    const counts = [["当時の問い", report.escalations.length], ["判断の記録", decisions.length]].filter(([, count]) => count);
    details.append(element("summary", "", counts.map(([label, count]) => `${label}${count}件`).join("、")));
    if (report.escalations.length) {
      const questions = element("ul", "process-loop-list process-loop-questions");
      questions.append(...questionItems(report.escalations, report.lanes));
      details.append(questions);
    }
    const list = element("ul", "process-loop-list");
    for (const line of decisions) {
      const label = [decisionKinds[line.kind] ?? line.kind, decisionOutcomes[line.outcome]].filter(Boolean).join("・");
      list.append(element("li", "", `${label}: ${line.summary}`));
    }
    if (decisions.length) details.append(list);
    lines.push(details);
  }
  body.replaceChildren(...lines);
}

function reportArticle(report) {
  const article = element("article", "process-loop-entry");
  article.id = `report-${report.report_id}`;
  const heading = element("h4", "section-heading", `${clock(report.at)} ${kindLabels[report.kind] ?? report.kind}`);
  heading.tabIndex = -1;
  const body = element("div", "process-loop-report-body");
  article.append(heading, body);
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
  if (!reports.size) reportList.replaceChildren(element("p", "empty-state", "報告はまだ無い。"));
  moreButton.hidden = !olderCursor;
  const target = new URL(location.href).searchParams.get("report");
  if (target && !focusedOnce && articles.has(target)) {
    focusedOnce = true;
    const heading = articles.get(target).article.querySelector("h4");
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
