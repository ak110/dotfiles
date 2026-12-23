import {SERVE_HOST, formatDisplayTime, identifierElement, recordUpdateSuccess, recoverRead, setDisplayedReadError, setUpdateError, textWithIdentifiers} from "./common.js";
import {registerScreen} from "./shell.js";
import "./process_loop_drain.js";
import {failDirectives, refreshDirectives, showDirectivesCount} from "./process_loop_directives.js";
import {showGlatasks} from "./process_loop_glatasks.js";
import "./process_loop_intervene.js";
import {BACKGROUND_REFRESH_MS, KEPT_KINDS, READING, SCREEN, UNKNOWN, kept, keptFor, placeUrl, prepare, prepareOtherPlaces, tabTops, view} from "./process_loop_places.js";
import {failReports, refreshReports} from "./process_loop_reports.js";
import {refreshRepositories, repositoriesUnavailable} from "./process_loop_repositories.js";
import {followHost, keepTail, loadIfEmpty, loadOlderNearTop, refresh} from "./process_loop_transcript.js";

// process-loop画面の状況欄、場所の選択、タブと、各タブの更新の契機。  // pyfltr: allow-comment
// オーケストレーターは画面の外で発話を足すため、最新の発話をこの間隔で読み足す。  // pyfltr: allow-comment
const REFRESH_MS = 10_000;
const scroller = document.getElementById("process-loop-app");
const transcript = document.getElementById("process-loop-transcript");
const placeSelect = document.getElementById("process-loop-place");
const switchingNotice = document.getElementById("process-loop-switching");
let placesKey = null;
let announcedKey = null;

const statusSummary = document.getElementById("process-loop-status-summary");
const overview = document.getElementById("process-loop-overview");
const overviewButton = document.getElementById("process-loop-overview-button");
const directivesButton = document.getElementById("process-loop-directives-button");
const logButton = document.getElementById("process-loop-log-button");
const directivesPanel = document.getElementById("process-loop-directives");
const statusAtText = document.getElementById("process-loop-status-at");
const SUPERVISOR_STOPPED = "スーパーバイザーの停止";
let lastOrchestrator = null;
let statusHost = null;
let statusPending = false;
let statusChanged = false;
let statusAt = null;
let sampleTime = null;
let sampleUnavailable = false;
let lastStatus = null;

// pyfltr: allow-comment ordinary: 通常の状態。操作が要らないため目に見える所へは出さず、読み上げでだけ確かめられるようにする。
function statusPairs(rows) {
  return rows.map(([label, value, ordinary = false]) => {
    const pair = document.createElement("div");
    if (ordinary) pair.className = "visually-hidden";
    const term = document.createElement("dt");
    const description = document.createElement("dd");
    term.textContent = label;
    description.replaceChildren(...textWithIdentifiers(value));
    pair.append(term, description);
    return pair;
  });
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
    view.names = new Map(listed.map(place => [place.host, placeName(place)]));
    placeSelect.hidden = !listed.length;
    placeSelect.replaceChildren(...listed.map(place => new Option(`${placeName(place)}${place.answered ? "" : "（応答なし）"}`, place.host)));
  }
  placeSelect.value = host;
  const key = JSON.stringify([places, host]);
  if (key === announcedKey && !switched) return;
  announcedKey = key;
  const shown = places.find(place => place.host === host) ?? null;
  announcePlace(shown && {host, address: shown.place, name: view.names.get(host) ?? null, label: placeName(shown)});
}

let announcedPlace = null;
function announcePlace(place) {
  announcedPlace = place;
  document.dispatchEvent(new CustomEvent("atk-loop-place", {detail: place}));
}

// pyfltr: allow-comment 選択の表示は選んだ瞬間に替わるため、応答を受けるまで前の場所の内容と介入の宛先を隠す。
function selectPlace(host) {
  setUpdateError(SCREEN, "place");
  if (!view.names.has(host)) return;
  view.switching ??= {selection: view.selected};
  view.selected = host;
  placeSelect.value = host;
  if (statusPending) statusChanged = true;
  if (host === view.wanted) {
    restorePlace();
    return;
  }
  const data = keptFor("status", host);
  if (data) {
    endSwitching();
    applyStatus({...data, places: lastStatus?.places ?? data.places}, true);
    if (!statusPending) void refreshStatus();
    return;
  }
  statusAtText.hidden = true;
  statusSummary.replaceChildren(...statusPairs([["スーパーバイザー", READING, true], ["オーケストレーター", READING]]));
  switchingNotice.textContent = `${view.names.get(host)}の内容を読み込んでいます。`;
  scroller.setAttribute("aria-busy", "true");
  showDirectivesCount();
  document.dispatchEvent(new CustomEvent("atk-loop-place", {detail: {switching: true}}));
  if (!statusPending) void refreshStatus();
}
placeSelect.addEventListener("change", () => selectPlace(placeSelect.value));

function endSwitching() {
  view.switching = null;
  switchingNotice.textContent = "";
  scroller.removeAttribute("aria-busy");
  showDirectivesCount();
}

// pyfltr: allow-comment 切り替えをやめ、隠していた内容を選択の表示とともに元の場所のものへ戻す。
function restorePlace() {
  endSwitching();
  placeSelect.value = view.wanted;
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
  const stopped = data.actions[SUPERVISOR_STOPPED];
  // pyfltr: allow-comment スーパーバイザーが止まっていればオーケストレーターも止まるため、見えるのは原因の側だけにする。
  const ordinary = ["動作中", "待機中", ...(stopped ? ["停止"] : [])];
  statusSummary.replaceChildren(...statusPairs([
    ["スーパーバイザー", state(stopped), stopped === false],
    ["オーケストレーター", lastOrchestrator ?? UNKNOWN, ordinary.includes(lastOrchestrator)],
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

let activeTab = "overview";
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
  if (name === "intervene") void showGlatasks();
  if (name === "log") {
    keepTail();
    loadOlderNearTop();
  }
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

function applyStatus(data, switched) {
  const host = data.host ?? "";
  if (switched) statusAt = null;
  showPlaces(data.places ?? [], host, switched);
  const key = JSON.stringify(data);
  if (key !== statusAt) {
    displayStatus(data);
    sampleTime = data.at * 1000;
    statusAt = key;
  }
  showSampleTime(data.stale);
  const previous = view.wanted;
  view.wanted = host;
  followHost(host, previous);
  void refreshReports(host);
  void refreshDirectives(host);
  void refreshRepositories(host);
  prepareOtherPlaces();
}

async function refreshStatus() {
  if (statusPending || document.hidden) return;
  statusPending = true;
  const requested = view.selected;
  try {
    const response = await recoverRead(SCREEN, placeUrl("status", requested));
    if (!response.ok) throw new Error(`オーケストレーターの状況を取得できません（HTTP ${response.status}）。`);
    const data = await response.json();
    // pyfltr: allow-comment 応答を待つ間に別の場所が選ばれたら、前の場所の応答は使わない。
    if (requested !== view.selected) {
      statusChanged = true;
      return;
    }
    if (view.selected !== null && view.selected !== (data.host ?? "")) view.selected = null;
    const switched = view.switching !== null;
    if (switched) endSwitching();
    kept.set(`status ${data.host ?? ""}`, data);
    applyStatus(data, switched);
    recordUpdateSuccess(SCREEN, "status");
  } catch (error) {
    if (requested !== view.selected) return;
    if (view.switching) {
      view.selected = view.switching.selection;
      const name = view.names.get(requested);
      restorePlace();
      setUpdateError(SCREEN, "place", `${name}へ切り替えられません。${error.message}`, () => selectPlace(requested));
      return;
    }
    showSampleTime(true);
    // pyfltr: allow-comment 場所の一覧が残る間は、選択表示と違う場所の発話を採らない。
    if (!view.names.size) view.wanted = null;
    failReports();
    failDirectives();
    repositoriesUnavailable("");
    loadIfEmpty();
    setDisplayedReadError(SCREEN, "status", error.message, refreshStatus);
  } finally {
    statusPending = false;
    if (statusChanged) {
      statusChanged = false;
      void refreshStatus();
    }
  }
}

let updatedAt = 0;
function update() {
  updatedAt = Date.now();
  void refreshStatus();
  void refresh();
}

// 開いた時は準備済みの内容をそのまま見せ、新しい発話だけを読み足す。  // pyfltr: allow-comment
document.addEventListener("atk-screen-change", event => {
  if (event.detail !== SCREEN) return;
  keepTail();
  loadOlderNearTop();
  update();
});

setInterval(() => {
  if (document.body.dataset.screen === SCREEN || Date.now() - updatedAt >= BACKGROUND_REFRESH_MS) update();
}, REFRESH_MS);

const OBSERVED = {"loop-status": "status", "loop-reports": "reports", "loop-directives": "directives", "loop-repositories": "repositories"};
document.addEventListener("atk-observation", ({detail}) => {
  if (detail.kind === "resync") {
    if (view.wanted === null) return;
    // pyfltr: allow-comment 購読が切れていた間の変更は知らせが届いていないため、手元の内容を取り直す。
    void refreshRepositories(view.wanted, true);
    for (const host of view.names.keys()) {
      if (host !== view.wanted) for (const kind of KEPT_KINDS) void prepare(kind, host, {fresh: true});
    }
    return;
  }
  const kind = OBSERVED[detail.kind];
  if (kind && detail.host !== undefined && detail.host !== view.wanted && view.names.has(detail.host)) {
    void prepare(kind, detail.host, {fresh: true});
    return;
  }
  if (detail.kind === "loop-log") void refresh();
  if (kind === "reports") void refreshReports(view.wanted);
  if (kind === "directives") void refreshDirectives(view.wanted);
  if (kind === "repositories" && view.wanted !== null) void refreshRepositories(view.wanted, true);
  if (kind === "status") {
    if (statusPending) statusChanged = true;
    else void refreshStatus();
  }
});
window.addEventListener("popstate", restoreTabFromUrl);
registerScreen(SCREEN, {init: () => {
  restoreTabFromUrl();
  update();
}});
