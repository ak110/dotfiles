import {BASE_PATH, SERVE_HOST, formatDisplayTime, identifierElement, orderedRepositories, recordUpdateSuccess, recoverRead, repositoryShortName, requireAnswer, setBusy, setDisplayedReadError, setUpdateError, textWithIdentifiers, unansweredText} from "./common.js";
import {writeRequest} from "./write_request.js";
import {renderSessionEvent} from "./session_event.js";
import {decorateWiReferences, wiLink} from "./wi_reference.js";
import {registerScreen} from "./shell.js";
import "./process_loop_drain.js";
import {showGlatasks} from "./process_loop_glatasks.js";
import {prepareIntervention} from "./process_loop_intervene.js";

// process-loop画面。歴代のオーケストレーターの発話を古い順に並べ、初回は最新のページを最下部から見せ、上へ読み進めた時に古いページを足す。  // pyfltr: allow-comment
const SCREEN = "process-loop";
const PAGE_SIZE = 200;
// オーケストレーターは画面の外で発話を足すため、最新の発話をこの間隔で読み足す。  // pyfltr: allow-comment
const REFRESH_MS = 10_000;
// 別の画面を表示している間も読み足し、切り替えた時に読み込みを待たせない。  // pyfltr: allow-comment
const BACKGROUND_REFRESH_MS = 30_000;
const REFRESH_SIZE = 50;
const FOLLOW_TAIL_PX = 48;
// 先頭からこの距離以内まで読み進めたら、古いページを読み足す。  // pyfltr: allow-comment
const LOAD_AHEAD_PX = 400;
const scroller = document.getElementById("process-loop-app");
const transcript = document.getElementById("process-loop-transcript");
let before = null;
let loading = false;
let generation = 0;
let rendered = 0;
let newest = null;
// pyfltr: allow-comment 表示中の発話を読んだホスト（serveのホストは空文字列）。発話の位置とbeforeはこのホストの記録の中の位置である。
let shownHost = null;
// pyfltr: allow-comment 状況欄が最後に示したホスト（未取得はnull）。発話はこのホストの応答だけを採り、読み直しの最中も更新する。
let wantedHost = null;
// pyfltr: allow-comment 読みたいホストと違うホストの応答が続いた時は、すぐの読み直しを1回に限り、以降は10秒ごとの更新で読み直す。
let mismatchRetried = false;
// pyfltr: allow-comment 同じURLの読み取りは進行中の応答を共有するため、ホストが替わったら旧ホストへの読み取りを中止して新しい要求を出す。
let pageReads = new AbortController();
let refreshing = false;
// pyfltr: allow-comment ユーザーが選んだ場所（serveの動く場所は空文字列）。未選択のnullと、選んだ場所が止まった後は、サーバーが選ぶ場所を見せる。
let selectedPlace = null;
// pyfltr: allow-comment 切り替えの応答を待つ間だけ、失敗した時に戻す選択（selectedPlaceの前の値）を持つ。
let switching = null;
const placeSelect = document.getElementById("process-loop-place");
const switchingNotice = document.getElementById("process-loop-switching");
let placesKey = null;
let announcedKey = null;
// pyfltr: allow-comment 一覧に出している場所の名前。一覧が無い時（2か所未満）は空で、文は一覧の無い時の呼び方のままにする。
let placeNames = new Map();
// 最新の発話へ追従しているか。状況欄や通知の表示で発話の欄の高さが変わっても、ユーザーが上へ戻すまで追従を保つ。  // pyfltr: allow-comment
let followingTail = true;
let lastScrollTop = 0;

const statusSummary = document.getElementById("process-loop-status-summary");
const overview = document.getElementById("process-loop-overview");
const previousReport = document.getElementById("report-previous");
const nextReport = document.getElementById("report-next");
const latestReport = document.getElementById("report-latest");
let reportIndex = 0;
const reportBody = document.getElementById("process-loop-report");
const reportState = document.getElementById("process-loop-report-state");
const overviewButton = document.getElementById("process-loop-overview-button");
const directivesButton = document.getElementById("process-loop-directives-button");
const logButton = document.getElementById("process-loop-log-button");
const directivesPanel = document.getElementById("process-loop-directives");
const directivesState = document.getElementById("process-loop-directives-state");
const directivesResult = document.getElementById("process-loop-directives-result");
const directivesBody = document.getElementById("process-loop-directives-body");
const keptEmpty = document.getElementById("process-loop-kept-empty");
const keptList = document.getElementById("process-loop-kept-list");
const laneReasonEmpty = document.getElementById("process-loop-lane-reason-empty");
const laneReasonList = document.getElementById("process-loop-lane-reason-list");
const statusAtText = document.getElementById("process-loop-status-at");
const UNKNOWN = "未確認";
const READING = "取得中…";
const SUPERVISOR_STOPPED = "スーパーバイザーの停止";
let lastOrchestrator = null;
let statusHost = null;
let statusPending = false;
let statusChanged = false;
let statusAt = null;
let sampleTime = null;
let sampleUnavailable = false;
let lastStatus = null;

function statusPairs(rows) {
  return rows.map(([label, value]) => {
    const pair = document.createElement("div");
    const term = document.createElement("dt");
    const description = document.createElement("dd");
    term.textContent = label;
    description.replaceChildren(...textWithIdentifiers(value));
    pair.append(term, description);
    return pair;
  });
}

function placeUrl(path, host) {
  return `${BASE_PATH}/api/process-loop/${path}${host === null ? "" : `?${new URLSearchParams({place: host})}`}`;
}

function placeName(place) {
  return place.host || place.place || SERVE_HOST;
}

// pyfltr: allow-comment 動いている場所が2つ以上の時だけ選択を出し、選んだ場所の内容へ切り替える。
// pyfltr: allow-comment 「介入」の欄は、表示中の場所を起動先と1回限りの伝言の宛先に使う。
function showPlaces(places, host, switched) {
  // pyfltr: allow-comment 開いている選択肢を閉じないよう、選択肢は中身が変わった時だけ作り直す。
  const listKey = JSON.stringify(places);
  if (listKey !== placesKey) {
    placesKey = listKey;
    const listed = places.length < 2 ? [] : places;
    placeNames = new Map(listed.map(place => [place.host, placeName(place)]));
    placeSelect.hidden = !listed.length;
    placeSelect.replaceChildren(...listed.map(place => new Option(`${placeName(place)}${place.answered ? "" : "（応答なし）"}`, place.host)));
  }
  placeSelect.value = host;
  const key = JSON.stringify([places, host]);
  if (key === announcedKey && !switched) return;
  announcedKey = key;
  const shown = places.find(place => place.host === host) ?? null;
  announcePlace(shown && {host, address: shown.place, name: placeNames.get(host) ?? null, label: placeName(shown)});
}

let announcedPlace = null;
function announcePlace(place) {
  announcedPlace = place;
  document.dispatchEvent(new CustomEvent("atk-loop-place", {detail: place}));
}

// pyfltr: allow-comment 選択の表示は選んだ瞬間に替わるため、応答を受けるまで前の場所の内容と介入の宛先を隠す。
function selectPlace(host) {
  setUpdateError(SCREEN, "place");
  if (!placeNames.has(host)) return;
  switching ??= {selection: selectedPlace};
  selectedPlace = host;
  placeSelect.value = host;
  if (statusPending) statusChanged = true;
  if (host === wantedHost) {
    restorePlace();
    return;
  }
  statusAtText.hidden = true;
  statusSummary.replaceChildren(...statusPairs([["スーパーバイザー", READING], ["オーケストレーター", READING]]));
  switchingNotice.textContent = `${placeNames.get(host)}の内容を読み込んでいます。`;
  scroller.setAttribute("aria-busy", "true");
  showDirectivesCount();
  document.dispatchEvent(new CustomEvent("atk-loop-place", {detail: {switching: true}}));
  if (!statusPending) void refreshStatus();
}
placeSelect.addEventListener("change", () => selectPlace(placeSelect.value));

function endSwitching() {
  switching = null;
  switchingNotice.textContent = "";
  scroller.removeAttribute("aria-busy");
  showDirectivesCount();
}

// pyfltr: allow-comment 切り替えをやめ、隠していた内容を選択の表示とともに元の場所のものへ戻す。
function restorePlace() {
  endSwitching();
  placeSelect.value = wantedHost;
  if (lastStatus) displayStatus(lastStatus);
  showSampleTime(sampleUnavailable);
  announcePlace(announcedPlace);
}

function drainText(drain) {
  const count = drain.workers === null ? "確認中" : `${drain.workers}件`;
  return `残りの担当 ${count}。待っている理由: ${drain.waiting.join("、")}`;
}

function displayStatus(data) {
  lastStatus = data;
  const state = stopped => stopped == null ? UNKNOWN : stopped ? "停止" : "稼働中";
  if (statusHost !== data.host) {
    lastOrchestrator = null;
    statusHost = data.host;
  }
  lastOrchestrator = data.orchestrator_status ?? lastOrchestrator;
  statusSummary.replaceChildren(...statusPairs([
    ["スーパーバイザー", state(data.actions[SUPERVISOR_STOPPED])],
    ["オーケストレーター", lastOrchestrator ?? UNKNOWN],
    ...(data.drain ? [["終了待ち", drainText(data.drain)]] : []),
  ]));
  document.dispatchEvent(new CustomEvent("atk-loop-status", {detail: {
    host: data.host ?? "",
    running: data.actions[SUPERVISOR_STOPPED] === false,
    drain: data.drain ?? null,
    publishes: data.publishes ?? [],
  }}));
}

function showSampleTime(unavailable) {
  sampleUnavailable = unavailable;
  const stale = sampleTime !== null && Date.now() - sampleTime >= 30 * 60_000;
  statusAtText.hidden = !unavailable && !stale;
  if (statusAtText.hidden) return;
  if (sampleTime === null) statusAtText.textContent = "集計できません";
  else statusAtText.replaceChildren("前回集計 ", identifierElement(formatDisplayTime(sampleTime)));
}

let reportHost = null;
let reportRequest = null;
let reports = [];
let directivesHost = null;
let directivesRequest = null;
let lastDirectivesKey = null;
let directivesCount = 0;
let activeTab = "overview";
const tabTops = {overview: 0, repositories: 0, directives: 0, log: 0, intervene: 0};
const tabDefs = [
  {name: "overview", button: overviewButton, panel: overview},
  {name: "repositories", button: document.getElementById("process-loop-repositories-button"), panel: document.getElementById("process-loop-repositories-panel")},
  {name: "directives", button: directivesButton, panel: directivesPanel},
  {name: "log", button: logButton, panel: transcript},
  {name: "intervene", button: document.getElementById("process-loop-intervene-button"), panel: document.getElementById("process-loop-intervene")},
];

function showTab(name) {
  if (name === activeTab) return;
  tabTops[activeTab] = scroller.scrollTop;
  activeTab = name;
  for (const tab of tabDefs) {
    const selected = tab.name === name;
    tab.panel.hidden = !selected;
    tab.button.setAttribute("aria-selected", String(selected));
    tab.button.tabIndex = selected ? 0 : -1;
  }
  scroller.scrollTop = tabTops[name];
  if (name === "repositories" && wantedHost !== null) void refreshRepositories(wantedHost);
  if (name === "intervene") {
    prepareIntervention();
    void showGlatasks();
  }
  if (name === "log" && followingTail) followTail();
  if (name === "log") loadOlderNearTop();
}
// pyfltr: allow-comment 選んだタブをURLに残し、再読込と別の画面からの復帰で同じタブを開く。
function chooseTab(name) {
  showTab(name);
  const url = new URL(location.href);
  if (name === "overview") url.searchParams.delete("tab");
  else url.searchParams.set("tab", name);
  history.replaceState(history.state, "", url);
}

function restoreTabFromUrl() {
  if (document.body.dataset.screen !== SCREEN) return;
  const name = new URLSearchParams(location.search).get("tab");
  showTab(tabDefs.some(tab => tab.name === name) ? name : "overview");
}
for (const tab of tabDefs) {
  tab.button.addEventListener("click", () => chooseTab(tab.name));
  tab.button.addEventListener("keydown", event => {
    if (!["ArrowRight", "ArrowLeft", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const index = tabDefs.indexOf(tab);
    const nextIndex = event.key === "Home" ? 0
      : event.key === "End" ? tabDefs.length - 1
      : (index + (event.key === "ArrowRight" ? 1 : tabDefs.length - 1)) % tabDefs.length;
    const next = tabDefs[nextIndex];
    chooseTab(next.name);
    next.button.focus();
  });
}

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

function reportUnavailable() {
  reportState.hidden = false;
  reportState.textContent = reports.length ? "最新の報告を取得できません。前回取得した内容です。" : "報告を取得できません。";
}

async function refreshReports(host) {
  if (reportHost !== host) {
    reportRequest?.abort();
    document.getElementById("scheduled-releases")?.remove();
    reportHost = host;
    reports = [];
    renderReport(0);
    reportState.hidden = false;
    reportState.textContent = "取得中…";
  } else if (reportRequest && !reportRequest.signal.aborted) return;
  const request = new AbortController();
  reportRequest = request;
  try {
    const response = await recoverRead(SCREEN, placeUrl("reports", host), {signal: request.signal});
    const data = await response.json();
    if (request.signal.aborted) return;
    if (!response.ok || (data.host ?? "") !== host || !Array.isArray(data.reports)) {
      reportUnavailable();
      return;
    }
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
  } catch {
    if (!request.signal.aborted) reportUnavailable();
  } finally {
    if (reportRequest === request) reportRequest = null;
  }
}

function directivesUnavailable() {
  directivesState.hidden = false;
  directivesState.textContent = lastDirectivesKey ? "最新の指示を取得できません。前回取得した内容です。" : "指示を取得できません。";
}

function showDirectivesCount() {
  directivesButton.textContent = directivesCount && !switching ? `指示 (${directivesCount})` : "指示";
}

function setDirectivesResult(text, kind) {
  directivesResult.hidden = !text;
  if (kind) directivesResult.dataset.tone = kind;
  else delete directivesResult.dataset.tone;
  directivesResult.setAttribute("role", kind === "error" ? "alert" : "status");
  directivesResult.textContent = text;
}

async function releaseKeptDirective(id, button) {
  if (button.getAttribute("aria-disabled") === "true") return;
  setBusy(button, true);
  setDirectivesResult("", "");
  try {
    const response = requireAnswer(await writeRequest(`${BASE_PATH}/api/process-loop/tell/${encodeURIComponent(id)}/release`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
    }));
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      setDirectivesResult(data.error ?? `解除の伝言を送れません（HTTP ${response.status}）。`, "error");
      setBusy(button, false);
      button.focus();
      return;
    }
    setDirectivesResult(`指示 ${id} の解除を送信しました（伝言ID: ${data.id}）。スーパーバイザーへ届くと一覧から外れます。`, "success");
    // pyfltr: allow-comment 届いて一覧から外れるまで行は残るため、二重に送らせない。
    setBusy(button, false);
    button.setAttribute("aria-disabled", "true");
    directivesResult.focus();
    void refreshDirectives(wantedHost);
  } catch {
    setDirectivesResult(unansweredText("解除の伝言を送れた", "一覧を見て、指示が残り続けるならもう一度押してください。"), "error");
    setBusy(button, false);
    button.focus();
  }
}

function renderDirectiveRow(row, {releasable}) {
  const item = document.createElement("li");
  item.className = "process-loop-directive-item ui-stack";
  item.dataset.density = "compact";
  const header = document.createElement("div");
  header.className = "process-loop-directive-meta ui-actions";
  if (row.id) {
    const id = identifierElement(row.id);
    id.classList.add("secondary-text");
    header.append(id);
  }
  if (typeof row.at === "number") {
    const time = document.createElement("span");
    time.className = "secondary-text";
    time.textContent = formatDisplayTime(row.at * 1000);
    header.append(time);
  }
  if (releasable && row.id) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "button-secondary process-loop-directive-release";
    button.dataset.end = "";
    button.textContent = "解除";
    button.setAttribute("aria-label", `解除: ${row.id}`);
    button.addEventListener("click", () => void releaseKeptDirective(row.id, button));
    header.append(button);
  }
  const body = document.createElement("p");
  body.className = "process-loop-directive-text";
  body.replaceChildren(...textWithIdentifiers(String(row.text ?? "")));
  item.append(header, body);
  return item;
}

function renderDirectives(kept, laneReasonState, laneReason) {
  directivesBody.hidden = false;
  keptEmpty.hidden = kept.length > 0;
  keptList.replaceChildren(...kept.map(row => renderDirectiveRow(row, {releasable: true})));
  const recorded = laneReasonState === "ok" && laneReason !== null && typeof laneReason === "object";
  laneReasonEmpty.hidden = recorded;
  laneReasonEmpty.textContent = laneReasonState === "none"
    ? "記録されている段取りはありません。"
    : "段取りを読み取れません。このホストのatkが古い場合は、更新すると表示されます。";
  laneReasonList.replaceChildren(...(recorded ? [renderDirectiveRow(laneReason, {releasable: false})] : []));
  directivesCount = kept.length + (recorded ? 1 : 0);
  showDirectivesCount();
}

async function refreshDirectives(host) {
  if (directivesHost !== host) {
    directivesRequest?.abort();
    directivesHost = host;
    lastDirectivesKey = null;
    tabTops.directives = 0;
    setDirectivesResult("", "");
    directivesBody.hidden = true;
    directivesState.hidden = false;
    directivesState.textContent = "取得中…";
    directivesCount = 0;
    showDirectivesCount();
  } else if (directivesRequest && !directivesRequest.signal.aborted) return;
  const request = new AbortController();
  directivesRequest = request;
  try {
    const response = await recoverRead(SCREEN, placeUrl("directives", host), {signal: request.signal});
    const data = await response.json();
    if (request.signal.aborted) return;
    if (!response.ok || (data.host ?? "") !== host || data.state !== "ok" || !Array.isArray(data.kept)) {
      directivesUnavailable();
      return;
    }
    directivesState.hidden = true;
    directivesState.textContent = "";
    const key = JSON.stringify({kept: data.kept, laneReasonState: data.lane_reason_state, laneReason: data.lane_reason});
    if (key === lastDirectivesKey) return;
    lastDirectivesKey = key;
    renderDirectives(data.kept, data.lane_reason_state, data.lane_reason ?? null);
  } catch {
    if (!request.signal.aborted) directivesUnavailable();
  } finally {
    if (directivesRequest === request) directivesRequest = null;
  }
}

// pyfltr: allow-comment 集計は全部のWIとレーンの登録を読むため、タブを開いている間だけ、この間隔で読み直す。
const REPOSITORIES_MS = 30_000;
// pyfltr: allow-comment ワークアイテム画面の一覧の上にある件数（wi_list.js）と同じ名前・順・数え方にする。並びはindex.htmlの表の列と合わせる。
const REPOSITORY_COUNTS = ["unstarted", "waiting", "processing"];
const LANE_STATE_LABELS = {"担当が動作中": "動作中"};
const repositoriesState = document.getElementById("process-loop-repositories-state");
const repositoryTable = document.getElementById("process-loop-repositories");
const repositoryRows = document.getElementById("process-loop-repositories-body");
let repositoriesHost = null;
let repositoriesRequest = null;
let repositoriesKey = null;
let repositoriesReadAt = 0;

function tableCell(tag, role, ...children) {
  const cell = document.createElement(tag);
  cell.setAttribute("role", role);
  cell.append(...children);
  return cell;
}

// pyfltr: allow-comment 0件は空欄に見せ、件数のある所が目立つようにする。
function countCell(count) {
  if (count !== 0) return tableCell("td", "cell", String(count));
  const zero = document.createElement("span");
  zero.className = "visually-hidden";
  zero.textContent = "0";
  return tableCell("td", "cell", zero);
}

function repositoryLanes(lanes) {
  const usage = document.createElement("span");
  usage.className = "process-loop-lane-usage";
  usage.textContent = lanes ? `${lanes.used} / ${lanes.limit}` : UNKNOWN;
  if (!lanes?.used) usage.dataset.idle = "";
  const states = document.createElement("span");
  states.className = "process-loop-lane-states ui-cluster";
  states.dataset.density = "loose";
  states.append(...Object.entries(lanes?.states ?? {}).filter(([, count]) => count).map(([name, count]) => {
    const state = document.createElement("span");
    if (name === "担当停止") state.dataset.state = "stopped";
    state.textContent = `${LANE_STATE_LABELS[name] ?? name} ${count}`;
    return state;
  }));
  const cell = tableCell("td", "cell", usage, states);
  cell.className = "process-loop-repository-lanes";
  cell.dataset.group = "";
  return cell;
}

function renderRepositories(rows) {
  const listed = orderedRepositories(rows, row => row.repo);
  const shortName = row => repositoryShortName(row.repo, row.short_name);
  repositoryRows.replaceChildren(...listed.map(row => {
    const line = document.createElement("tr");
    line.setAttribute("role", "row");
    // pyfltr: allow-comment 短い名前が重なる別のリポジトリは、見分けられるよう識別子で示す。
    const shared = listed.some(other => other.repo !== row.repo && shortName(other) === shortName(row));
    const name = shared ? row.repo : shortName(row);
    const heading = tableCell("th", "rowheader", identifierElement(row.branch === null ? name : `${name}（${row.branch}）`));
    heading.scope = "row";
    heading.title = row.name;
    if (heading.textContent.length > 9) heading.dataset.long = "";
    line.append(heading, ...REPOSITORY_COUNTS.map(key => countCell(row.counts[key])), repositoryLanes(row.lanes));
    return line;
  }));
  repositoryTable.hidden = !listed.length;
}

function repositoriesUnavailable(host) {
  repositoriesReadAt = 0;
  repositoriesState.hidden = false;
  repositoriesState.textContent = repositoriesKey
    ? "最新の件数を取得できません。前回取得した内容です。"
    : `件数を取得できません。${host ? "この場所のatkが古い場合は、更新すると表示されます。" : ""}`;
}

async function refreshRepositories(host) {
  if (repositoriesHost !== host) {
    repositoriesRequest?.abort();
    repositoriesHost = host;
    repositoriesKey = null;
    repositoriesReadAt = 0;
    tabTops.repositories = 0;
    repositoryTable.hidden = true;
    repositoriesState.hidden = false;
    repositoriesState.textContent = READING;
  } else if (repositoriesRequest && !repositoriesRequest.signal.aborted) return;
  if (activeTab !== "repositories" || Date.now() - repositoriesReadAt < REPOSITORIES_MS) return;
  const request = new AbortController();
  repositoriesRequest = request;
  repositoriesReadAt = Date.now();
  try {
    const response = await recoverRead(SCREEN, placeUrl("repositories", host), {signal: request.signal});
    const data = await response.json();
    if (request.signal.aborted) return;
    if (!response.ok || (data.host ?? "") !== host || data.state !== "ok" || !Array.isArray(data.repositories)) {
      repositoriesUnavailable(host);
      return;
    }
    // pyfltr: allow-comment 取得に失敗した後は、同じ内容が返っても失敗の文を消す。
    repositoriesState.hidden = data.repositories.length > 0;
    repositoriesState.textContent = data.repositories.length ? "" : "process-loopの対象のリポジトリはありません。";
    const key = JSON.stringify(data.repositories);
    if (key === repositoriesKey) return;
    repositoriesKey = key;
    renderRepositories(data.repositories);
  } catch {
    if (!request.signal.aborted) repositoriesUnavailable(host);
  } finally {
    if (repositoriesRequest === request) repositoriesRequest = null;
  }
}

async function refreshStatus() {
  if (statusPending || document.hidden) return;
  statusPending = true;
  const requested = selectedPlace;
  try {
    const response = await recoverRead(SCREEN, placeUrl("status", requested));
    if (!response.ok) throw new Error(`オーケストレーターの状況を取得できません（HTTP ${response.status}）。`);
    const data = await response.json();
    // pyfltr: allow-comment 応答を待つ間に別の場所が選ばれたら、前の場所の応答は使わない。
    if (requested !== selectedPlace) {
      statusChanged = true;
      return;
    }
    if (selectedPlace !== null && selectedPlace !== (data.host ?? "")) selectedPlace = null;
    const switched = switching !== null;
    if (switched) {
      endSwitching();
      statusAt = null;
    }
    showPlaces(data.places ?? [], data.host ?? "", switched);
    const key = JSON.stringify(data);
    if (key !== statusAt) {
      displayStatus(data);
      sampleTime = data.at * 1000;
      statusAt = key;
    }
    // pyfltr: allow-comment 状況欄が示すホストが替わり発話のホストと違えば、読み込み中の旧ホストの応答を待たずに発話を読み直す。
    showSampleTime(data.stale);
    const host = data.host ?? "";
    const previous = wantedHost;
    wantedHost = host;
    if (shownHost !== host && (shownHost !== null || (previous !== null && previous !== host))) switchHost(host);
    void refreshReports(host);
    void refreshDirectives(host);
    void refreshRepositories(host);
    recordUpdateSuccess(SCREEN, "status");
  } catch (error) {
    if (requested !== selectedPlace) return;
    if (switching) {
      selectedPlace = switching.selection;
      const name = placeNames.get(requested);
      restorePlace();
      setUpdateError(SCREEN, "place", `${name}へ切り替えられません。${error.message}`, () => selectPlace(requested));
      return;
    }
    showSampleTime(true);
    // pyfltr: allow-comment 場所の一覧が残る間は、選択表示と違う場所の発話を採らない。
    if (!placeNames.size) wantedHost = null;
    reportRequest?.abort();
    reportUnavailable();
    directivesRequest?.abort();
    directivesUnavailable();
    if (activeTab === "repositories") repositoriesUnavailable("");
    if (shownHost === null && !loading) void loadLatest();
    setDisplayedReadError(SCREEN, "status", error.message, refreshStatus);
  } finally {
    statusPending = false;
    if (statusChanged) {
      statusChanged = false;
      void refreshStatus();
    }
  }
}

async function fetchPage(cursor, limit = PAGE_SIZE) {
  const query = new URLSearchParams({limit: String(limit)});
  if (cursor) query.set("before", cursor);
  if (cursor) query.set("host", shownHost);
  const place = wantedHost ?? selectedPlace;
  if (place !== null) query.set("place", place);
  const response = await recoverRead(SCREEN, `${BASE_PATH}/api/process-loop/transcript?${query}`, {signal: pageReads.signal});
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(body?.error ?? `オーケストレーターの発話を取得できません（HTTP ${response.status}）。`);
  }
  return response.json();
}

// スーパーバイザーが監査役の結果を添えた伝言（`[audit-<連番>]`の項目を含む）。  // pyfltr: allow-comment
// 伝言の無い結果の項目は「伝言は無い。」を持ち、それ以外の監査の項目は処置を求める伝言を持つ。  // pyfltr: allow-comment
const AUDIT_ITEM = /^- \[audit-\d+\] .*$/gm;
const AUDIT_QUIET = "伝言は無い。";
// スーパーバイザーは監査の項目を伝言の末尾に置くので、最初の監査の行より前に`- `の行があれば他の項目がある。  // pyfltr: allow-comment
// 項目の本文が箇条書きを持つことがあるため、件数は数えない。  // pyfltr: allow-comment
const ITEM = /^- /m;

// 介入の伝言のうち、ユーザーの指示の本文。伝言は箇条書きの1項目で、後ろに決まった注記の行が続く。指示が持つ箇条書きは本文に残す。  // pyfltr: allow-comment
const USER_INSTRUCTION = /^- \[msg-[^\]]+\] ユーザーの指示（[^）]*）: ([\s\S]*?)(?=\n {2}- (?:受領時の操作: |続けて守る指示。|送り手の注記|\[msg-)|\n- \[|\n<\/|$(?![\s\S]))/gm;

function renderEvents(events) {
  const fragment = document.createDocumentFragment();
  for (const event of events) {
    const audits = event.kind === "injected" ? (event.text ?? "").match(AUDIT_ITEM) ?? [] : [];
    const block = renderSessionEvent(event, rendered++, {
      formatTime: formatDisplayTime,
      scope: transcript,
      openInitialWork: false,
    });
    if (audits.length) {
      const findings = audits.some(line => !line.includes(AUDIT_QUIET));
      block.classList.add("event-audit");
      block.classList.toggle("event-audit-findings", findings);
      const summary = block.querySelector(":scope > summary");
      // 伝言なしの監査は他の項目の伝言に添えて届くので、行は伝言のまま、監査は含まれる内容として示す。  // pyfltr: allow-comment
      const text = event.text ?? "";
      const others = ITEM.test(text.slice(0, text.search(/^- \[audit-\d+\] /m)));
      const state = `監査: ${findings ? "伝言あり" : "伝言なし"}${others ? "・他あり" : ""}`;
      let preview = summary.querySelector(".event-input-summary");
      if (!preview) {
        preview = document.createElement("span");
        preview.className = "event-input-summary text-clip";
        summary.append(preview);
      }
      preview.textContent = state;
      preview.title = state;
    }
    // pyfltr: allow-comment ユーザーの指示は、伝言をまとめて届けた自動挿入の行に埋もれないよう、ユーザーの発話として直前に見せる。
    if (event.kind === "injected") {
      for (const [, text] of (event.text ?? "").matchAll(USER_INSTRUCTION)) {
        fragment.append(renderSessionEvent({kind: "user", text, timestamp: event.timestamp}, rendered++, {
          formatTime: formatDisplayTime,
          scope: transcript,
        }));
      }
    }
    fragment.append(block);
  }
  return fragment;
}

function showPage(page) {
  before = page.before;
}

// pyfltr: allow-comment 旧ホストの発話を新しいホストのものと読めないよう、読み直しの間は旧ホストの発話を外して読み込み中と示す。
function showSwitching(host) {
  shownHost = null;
  followingTail = true;
  tabTops.log = 0;
  before = null;
  newest = null;
  const notice = document.createElement("p");
  notice.className = "empty-state";
  const name = placeNames.get(host) ?? (host || "serveのホスト");
  notice.textContent = host === selectedPlace
    ? `${name}の発話を読み込んでいます。`
    : `スーパーバイザーのホストが${name}へ替わったため、発話を読み直しています。`;
  transcript.replaceChildren(notice);
}

function switchHost(host) {
  mismatchRetried = false;
  pageReads.abort();
  pageReads = new AbortController();
  showSwitching(host);
  void loadLatest();
}

// pyfltr: allow-comment 状況欄のホストが未取得の間は、サーバーが選んだホストの応答を採る。
function acceptable(page) {
  return wantedHost === null || (page.host ?? "") === wantedHost;
}

async function loadLatest() {
  const current = ++generation;
  // pyfltr: allow-comment 前の表示の続きを読む再取得を残すと、読み直した発話へ重ねて足す。
  setUpdateError(SCREEN, "older");
  loading = true;
  transcript.setAttribute("aria-busy", "true");
  try {
    const page = await fetchPage(null);
    if (current !== generation) return;
    // pyfltr: allow-comment 状況欄が示すホストと違うホストの応答は採らず、読み直し中の表示のまま読みたいホストで読み直す。
    if (!acceptable(page)) {
      showSwitching(wantedHost);
      if (!mismatchRetried) {
        mismatchRetried = true;
        queueMicrotask(() => void loadLatest());
      }
      return;
    }
    mismatchRetried = false;
    rendered = 0;
    transcript.replaceChildren(renderEvents(page.events));
    if (!page.events.length) {
      const empty = document.createElement("p");
      empty.className = "empty-state";
      empty.textContent = "オーケストレーターの発話はまだありません。";
      transcript.append(empty);
    }
    showPage(page);
    shownHost = page.host ?? "";
    newest = page.events.at(-1)?.position ?? null;
    recordUpdateSuccess(SCREEN, "transcript");
    followTail();
  } catch (error) {
    if (current === generation) setDisplayedReadError(SCREEN, "transcript", error.message, loadLatest);
    return;
  } finally {
    if (current === generation) {
      loading = false;
      transcript.removeAttribute("aria-busy");
    }
  }
  loadOlderNearTop();
}

async function loadOlder() {
  const current = generation;
  let page;
  loading = true;
  try {
    page = await fetchPage(before);
  } catch (error) {
    if (current === generation) {
      loading = false;
      setDisplayedReadError(SCREEN, "older", error.message, loadOlder);
    }
    return;
  }
  if (current !== generation) return;
  loading = false;
  // pyfltr: allow-comment 表示するホストが替わったら、旧ホストの発話へ足さずに新しいホストの最新のページから読み直す。
  if ((page.host ?? "") !== shownHost || !acceptable(page)) {
    switchHost(wantedHost ?? page.host);
    return;
  }
  // 足した分だけ下へずらし、読んでいる発話を画面の同じ位置に保つ。  // pyfltr: allow-comment
  if (transcript.hidden) return;
  const height = scroller.scrollHeight;
  transcript.prepend(renderEvents(page.events));
  scroller.scrollTop += scroller.scrollHeight - height;
  showPage(page);
  recordUpdateSuccess(SCREEN, "older");
  loadOlderNearTop();
}

function isNewer(position) {
  if (!newest) return true;
  for (const [index, value] of position.entries()) {
    if (value !== newest[index]) return value > newest[index];
  }
  return false;
}

async function refresh() {
  if (loading || refreshing || document.hidden) return;
  // pyfltr: allow-comment 読みたいホストの応答をまだ採れていなければ、差分でなく最新のページから読み直す。
  if (shownHost === null) {
    void loadLatest();
    return;
  }
  const current = generation;
  refreshing = true;
  try {
    const page = await fetchPage(null, REFRESH_SIZE);
    if (current !== generation || loading) return;
    recordUpdateSuccess(SCREEN, "refresh");
    if ((page.host ?? "") !== shownHost || !acceptable(page)) {
      switchHost(wantedHost ?? page.host);
      return;
    }
    const fresh = page.events.filter(event => isNewer(event.position));
    if (!fresh.length) return;
    // 空の表示から初めて発話が届いた時と、前回から読み足しの件数を超えて増えた時は、  // pyfltr: allow-comment
    // 初回と同じく最新のページから読み直し、古い側を読む位置を保存する。  // pyfltr: allow-comment
    if (newest && fresh.length === page.events.length && page.before && !followingTail) return;
    if (!newest || (fresh.length === page.events.length && page.before)) {
      void loadLatest();
      return;
    }
    transcript.querySelector(":scope > .empty-state")?.remove();
    transcript.append(renderEvents(fresh));
    newest = fresh.at(-1).position;
    if (followingTail) followTail();
  } catch (error) {
    if (current === generation) setDisplayedReadError(SCREEN, "refresh", error.message, refresh);
  } finally {
    refreshing = false;
  }
}

function followTail() {
  if (transcript.hidden) return;
  scroller.scrollTop = scroller.scrollHeight;
  lastScrollTop = scroller.scrollTop;
  followingTail = true;
}

// 欄の高さの変化はscrollTopを変えないため、末尾に届いた時と上へ戻した時だけ追従を切り替える。  // pyfltr: allow-comment
function trackTail() {
  if (transcript.hidden) return;
  if (scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= FOLLOW_TAIL_PX) followingTail = true;
  else if (scroller.scrollTop < lastScrollTop) followingTail = false;
  lastScrollTop = scroller.scrollTop;
}

function loadOlderNearTop() {
  if (transcript.hidden || loading || !before || document.body.dataset.screen !== SCREEN) return;
  if (scroller.scrollTop <= LOAD_AHEAD_PX) void loadOlder();
}

scroller.addEventListener("scroll", trackTail, {passive: true});
scroller.addEventListener("scroll", loadOlderNearTop, {passive: true});
// 状況欄が後から伸びて発話の欄が縮んだ時なども、追従中なら最新の発話を画面の最下部に保つ。  // pyfltr: allow-comment
const tailKeeper = new ResizeObserver(() => {
  if (followingTail && document.body.dataset.screen === SCREEN) followTail();
});
tailKeeper.observe(scroller);
tailKeeper.observe(transcript);
let updatedAt = 0;
function update() {
  updatedAt = Date.now();
  void refreshStatus();
  void refresh();
}

// 開いた時は準備済みの内容をそのまま見せ、新しい発話だけを読み足す。  // pyfltr: allow-comment
document.addEventListener("atk-screen-change", event => {
  if (event.detail !== SCREEN) return;
  if (followingTail) followTail();
  loadOlderNearTop();
  update();
});

setInterval(() => {
  if (document.body.dataset.screen === SCREEN || Date.now() - updatedAt >= BACKGROUND_REFRESH_MS) update();
}, REFRESH_MS);

document.addEventListener("atk-observation", ({detail}) => {
  if (detail.kind === "loop-log") void refresh();
  if (detail.kind === "loop-reports") void refreshReports(wantedHost);
  if (detail.kind === "loop-directives") void refreshDirectives(wantedHost);
  if (detail.kind === "loop-status") {
    if (statusPending) statusChanged = true;
    else void refreshStatus();
  }
});
window.addEventListener("popstate", restoreTabFromUrl);
registerScreen(SCREEN, {init: () => {
  restoreTabFromUrl();
  update();
}});
