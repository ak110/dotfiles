import {formatDisplayTime} from "./common.js";
import {READING, keptFor, readPlace} from "./process_loop_places.js";
import {decorateWiReferences, wiLink} from "./wi_reference.js";

// pyfltr: allow-comment process-loop画面の「概要」に出す、1時間ごとの報告。
const previousReport = document.getElementById("report-previous");
const nextReport = document.getElementById("report-next");
const latestReport = document.getElementById("report-latest");
const reportBody = document.getElementById("process-loop-report");
const reportState = document.getElementById("process-loop-report-state");
let reportIndex = 0;
let reportHost = null;
let reportRequest = null;
let reports = [];

function renderReleases(releases) {
  const heading = [...reportBody.querySelectorAll("h2")].find(node => node.textContent.trim() === "次のリリース");
  if (!heading) return;
  let end = heading.nextElementSibling;
  while (end && end.tagName !== "H2") end = end.nextElementSibling;
  const body = heading.parentElement;
  if (releases === null) {
    const notice = document.createElement("p");
    notice.textContent = "一覧を取得できなかった";
    body.insertBefore(notice, end);
    return;
  }
  for (const [repo, items] of Object.entries(releases)) {
    if (!items.length) continue;
    const title = document.createElement("h3");
    title.textContent = repo;
    const list = document.createElement("ul");
    for (const item of items) {
      const line = document.createElement("li");
      line.append(wiLink(item.filename), " ", item.title);
      list.append(line);
    }
    body.insertBefore(title, end);
    body.insertBefore(list, end);
  }
}

function renderReport(index) {
  reportIndex = index;
  const row = reports[index];
  document.getElementById("report-navigation").hidden = !row;
  document.getElementById("report-time").textContent = row ? formatDisplayTime(row.at * 1000) : "";
  previousReport.disabled = index >= reports.length - 1;
  nextReport.disabled = latestReport.disabled = index === 0;
  // pyfltr: allow-comment serveが生HTMLを無効にして整形した本文だけを使う。
  reportBody.innerHTML = row?.html ?? "";
  if (row && Object.hasOwn(row, "next_release")) renderReleases(row.next_release);
  decorateWiReferences(reportBody);
}
previousReport.addEventListener("click", () => renderReport(reportIndex + 1));
nextReport.addEventListener("click", () => renderReport(reportIndex - 1));
latestReport.addEventListener("click", () => renderReport(0));

export function failReports() {
  reportRequest?.abort();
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
  for (const previous of schedule.querySelectorAll("p")) previous.remove();
  schedule.hidden = !data.scheduled?.length;
  for (const entry of data.scheduled ?? []) {
    const line = document.createElement("p");
    line.textContent = entry;
    schedule.append(line);
  }
  reportState.hidden = data.reports.length > 0;
  reportState.textContent = reportState.hidden ? "" : "まだ報告はありません。";
  if (JSON.stringify(reports) === JSON.stringify(data.reports)) return;
  const selected = reportIndex > 0 ? reports[reportIndex] : null;
  reports = data.reports;
  if (selected && reports.length && !reports.some(row => row.session === selected.session && row.at === selected.at)) {
    reports.push(selected);
  }
  renderReport(selected ? Math.max(0, reports.findIndex(row => row.session === selected.session && row.at === selected.at)) : 0);
}

export async function refreshReports(host) {
  if (reportHost !== host) {
    reportRequest?.abort();
    document.getElementById("scheduled-releases")?.remove();
    reportHost = host;
    reports = [];
    renderReport(0);
    const data = keptFor("reports", host);
    if (data) applyReports(data);
    else {
      reportState.hidden = false;
      reportState.textContent = READING;
    }
  } else if (reportRequest && !reportRequest.signal.aborted) return;
  const request = new AbortController();
  reportRequest = request;
  try {
    const data = await readPlace("reports", host, {signal: request.signal});
    if (request.signal.aborted) return;
    applyReports(data);
  } catch {
    if (!request.signal.aborted) reportUnavailable();
  } finally {
    if (reportRequest === request) reportRequest = null;
  }
}
