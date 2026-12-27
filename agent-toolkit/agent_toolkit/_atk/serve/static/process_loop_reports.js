import {formatDisplayTime, keepEqualNodes, loadingState} from "./common.js";
import {createCurrentRead} from "./current_read.js";
import {holdFocus} from "./focus_keeper.js";
import {keptFor, keptLoading, readPlace} from "./process_loop_places.js";
import {decorateWiReferences, wiLink} from "./wi_reference.js";

const previousReport = document.getElementById("report-previous");
const nextReport = document.getElementById("report-next");
const latestReport = document.getElementById("report-latest");
const reportBody = document.getElementById("process-loop-report");
const reportState = document.getElementById("process-loop-report-state");
let reportIndex = 0;
let reports = [];
let shownReport = null;

function titleNodes(title) {
  const parts = title.split("`");
  if (parts.length % 2 === 0) return [title];
  return parts.map((part, index) => {
    if (index % 2 === 0) return part;
    const code = document.createElement("code");
    code.textContent = part;
    return code;
  });
}

function renderReleases(releases) {
  const heading = [...reportBody.querySelectorAll("h2")].find(node => node.textContent.trim() === "次のリリース");
  if (!heading) return;
  let end = heading.nextElementSibling;
  let written = "";
  for (; end && end.tagName !== "H2"; end = end.nextElementSibling) written += `${end.textContent}\n`;
  const body = heading.parentElement;
  if (releases === null) {
    const notice = document.createElement("p");
    notice.textContent = "一覧を取得できなかった";
    body.insertBefore(notice, end);
    return;
  }
  for (const [repo, listed] of Object.entries(releases)) {
    const items = listed.filter(item => !written.includes(item.filename));
    if (!items.length) continue;
    const title = document.createElement("h3");
    title.textContent = repo;
    const list = document.createElement("ul");
    for (const item of items) {
      const line = document.createElement("li");
      line.append(wiLink(item.filename), " ", ...titleNodes(item.title));
      list.append(line);
    }
    body.insertBefore(title, end);
    body.insertBefore(list, end);
  }
}

function renderReport(index) {
  reportIndex = index;
  const row = reports[index];
  document.getElementById("process-loop-history").hidden = !row;
  document.getElementById("report-time").textContent = row ? formatDisplayTime(row.at * 1000) : "";
  previousReport.disabled = index >= reports.length - 1;
  nextReport.disabled = latestReport.disabled = index === 0;
  const key = JSON.stringify(row ?? null);
  if (key === shownReport) return;
  shownReport = key;
  reportBody.innerHTML = row?.html ?? "";
  if (row && Object.hasOwn(row, "next_release")) renderReleases(row.next_release);
  decorateWiReferences(reportBody);
}
previousReport.addEventListener("click", () => renderReport(reportIndex + 1));
nextReport.addEventListener("click", () => renderReport(reportIndex - 1));
latestReport.addEventListener("click", () => renderReport(0));

export function failReports() {
  if (reportRead.target !== undefined) reportRead.adopt(reportRead.target);
  reportUnavailable();
}

function reportUnavailable() {
  reportState.hidden = false;
  reportState.textContent = reports.length ? "最新の報告を取得できません。前回取得した内容です。" : "報告を取得できません。";
}

function applyReports(data) {
  let schedule = document.getElementById("scheduled-releases");
  if (!schedule) {
    schedule = document.createElement("details");
    schedule.id = "scheduled-releases";
    schedule.className = "ui-disclosure";
    const title = document.createElement("summary");
    title.className = "secondary-text";
    title.textContent = "定時便の処理状況";
    schedule.append(title);
    reportState.before(schedule);
  }
  schedule.hidden = !data.scheduled?.length;
  keepEqualNodes(schedule, [schedule.querySelector("summary"), ...(data.scheduled ?? []).map(entry => {
    const line = document.createElement("p");
    line.textContent = entry;
    return line;
  })]);
  reportState.hidden = data.reports.length > 0;
  reportState.textContent = reportState.hidden ? "" : "まだ報告はありません。";
  if (JSON.stringify(reports) === JSON.stringify(data.reports)) return;
  const selected = reportIndex > 0 ? reports[reportIndex] : null;
  reports = data.reports;
  if (selected && reports.length && !reports.some(row => row.session === selected.session && row.at === selected.at)) {
    reports.push(selected);
  }
  const restoreFocus = holdFocus(reportBody, {fallback: () => document.getElementById("process-loop-overview-button")});
  renderReport(selected ? Math.max(0, reports.findIndex(row => row.session === selected.session && row.at === selected.at)) : 0);
  restoreFocus();
}

const reportRead = createCurrentRead({
  kept: true, keptLoading: keptLoading("点検報告を取得中"),
  read: (host, {signal, opening, kept}) => readPlace("reports", host, {signal, fresh: !opening, kept}),
  show: applyReports,
  refuse: reportUnavailable,
});

export function refreshReports(host) {
  if (host === null) return;
  if (reportRead.target === host) {
    void reportRead.refresh();
    return;
  }
  document.getElementById("scheduled-releases")?.remove();
  reports = [];
  renderReport(0);
  const data = keptFor("reports", host);
  if (data) applyReports(data);
  else {
    reportState.hidden = false;
    reportState.replaceChildren(loadingState("点検報告を取得中"));
  }
  void reportRead.open(host);
}
