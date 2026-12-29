import {SERVE_HOST, contentShown, formatDisplayTime, identifierElement, recoverRead, resyncWhenVisible, setUpdateError, textWithIdentifiers} from "./common.js";
import {createCurrentRead} from "./current_read.js";
import {registerScreen, replaceUrl} from "./shell.js";
import {failDrain} from "./process_loop_drain.js";
import {failDirectives, refreshDirectives, showDirectivesCount} from "./process_loop_directives.js";
import {showGlatasks} from "./process_loop_glatasks.js";
import {BACKGROUND_REFRESH_MS, KEPT_KINDS, READING, SCREEN, UNKNOWN, kept, keptFor, keptLoading, placeFailure, placeUrl, prepare, prepareOtherPlaces, tabTops, view} from "./process_loop_places.js";
import {failReports, refreshReports} from "./process_loop_reports.js";
import {refreshRepositories, repositoriesUnavailable} from "./process_loop_repositories.js";
import {followHost, keepTail, loadIfEmpty, loadOlderNearTop, refresh, showLogState} from "./process_loop_transcript.js";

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
let statusAt = null;
let sampleTime = null;
let sampleUnavailable = false;
let lastStatus = null;

function statusPairs(rows) {
  return rows.map(([label, value, ordinary = false]) => {
    const pair = document.createElement("div");
    pair.className = ordinary ? "visually-hidden" : "ui-cluster";
    pair.dataset.density = "compact";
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

function showPlaces(places, host, switched, guessed = false) {
  const listKey = JSON.stringify(places);
  if (listKey !== placesKey) {
    placesKey = listKey;
    const listed = places.length < 2 ? [] : places;
    view.names = new Map(listed.map(place => [place.host, placeName(place)]));
    placeSelect.hidden = !listed.length;
    placeSelect.replaceChildren(...listed.map(place => new Option(`${placeName(place)}${place.answered ? "" : "（応答なし）"}`, place.host)));
  }
  placeSelect.value = host;
  // 控えた場所は、もう動いていないことがあるため、停止の宛先にしない。 pyfltr: allow-comment(判断の理由)
  if (guessed) return;
  const key = JSON.stringify([places, host]);
  if (key === announcedKey && !switched) return;
  announcedKey = key;
  const shown = places.find(place => place.host === host) ?? null;
  placeSelect.toggleAttribute("data-silent", shown !== null && !shown.answered);
  announcePlace(shown && {host, address: shown.place, name: view.names.get(host) ?? null, label: placeName(shown)});
}

let announcedPlace = null;
function announcePlace(place) {
  announcedPlace = place;
  document.dispatchEvent(new CustomEvent("atk-loop-place", {detail: place}));
}

// 選んだ場所（`view.selected`）とURLは、ユーザーの選択と「戻る」「進む」だけで変える。
// 未接続の場所も応答の候補に入らないため、応答で消すと、再び接続しても戻れない。 pyfltr: allow-comment(判断の理由)
function writePlaceUrl() {
  if (document.body.dataset.screen !== SCREEN) return;
  const url = new URL(location.href);
  if (view.selected === null) url.searchParams.delete("place");
  else url.searchParams.set("place", view.selected);
  if (url.href !== location.href) replaceUrl(url);
}

function restorePlaceFromUrl() {
  if (document.body.dataset.screen !== SCREEN) return;
  const requested = new URLSearchParams(location.search).get("place");
  if (requested === view.selected) return;
  if (view.wanted === null) {
    view.selected = requested;
    return;
  }
  // 場所の指定がないURLは、サーバーの既定（`process_loop_remote.py`の`select`）と同じ場所を指す。 pyfltr: allow-comment(連動先)
  const places = lastStatus?.places ?? [];
  const host = requested ?? (places.find(place => place.answered) ?? places[0])?.host;
  if (view.names.has(host)) {
    selectPlace(host);
    return;
  }
  if (view.switching) restorePlace();
  view.selected = requested;
  void statusRead.open(requested);
}

function selectPlace(host) {
  setUpdateError(SCREEN, "place");
  if (!view.names.has(host)) return;
  view.switching ??= {selection: view.selected};
  view.selected = host;
  writePlaceUrl();
  placeSelect.value = host;
  if (host === view.wanted) {
    restorePlace();
    void statusRead.open(host);
    return;
  }
  const data = keptFor("status", host);
  if (data) {
    endSwitching();
    applyStatus({...data, places: lastStatus?.places ?? data.places}, true);
    void statusRead.open(host);
    return;
  }
  statusAtText.hidden = true;
  statusSummary.replaceChildren(...statusPairs([["スーパーバイザー", READING, true], ["オーケストレーター", READING]]));
  switchingNotice.textContent = `${view.names.get(host)}の内容を読み込んでいます。`;
  scroller.setAttribute("aria-busy", "true");
  showDirectivesCount();
  document.dispatchEvent(new CustomEvent("atk-loop-place", {detail: {switching: true}}));
  void statusRead.open(host);
}
placeSelect.addEventListener("change", () => selectPlace(placeSelect.value));

function endSwitching() {
  view.switching = null;
  switchingNotice.textContent = "";
  scroller.removeAttribute("aria-busy");
  showDirectivesCount();
}

function restorePlace() {
  endSwitching();
  placeSelect.value = view.wanted ?? announcedPlace?.host;
  if (lastStatus) displayStatus(lastStatus);
  else statusSummary.replaceChildren();
  showSampleTime(sampleUnavailable);
  announcePlace(announcedPlace);
}

function drainText(drain) {
  if (drain.workers === null) return "残りの担当 確認中";
  return `残りの担当 ${drain.workers}件・理由 ${drain.waiting.length}件`;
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
  const ordinary = ["動作中", "待機中", ...(stopped ? ["停止"] : [])];
  statusSummary.replaceChildren(...statusPairs([
    ["スーパーバイザー", state(stopped), stopped === false],
    ["オーケストレーター", lastOrchestrator ?? UNKNOWN, ordinary.includes(lastOrchestrator)],
    ...(data.drain ? [["終了待ち", drainText(data.drain)]] : []),
  ]));
  if (data.earlier) return;
  document.dispatchEvent(new CustomEvent("atk-loop-status", {detail: {
    host: data.host ?? "",
    stopped: data.actions[SUPERVISOR_STOPPED],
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
  showLogState();
  scroller.scrollTop = tabTops[name];
  if (name === "intervene") void showGlatasks();
  if (name === "log") {
    keepTail();
    loadOlderNearTop();
  }
}
function chooseTab(name) {
  showTab(name);
  const url = new URL(location.href);
  if (name === "overview") url.searchParams.delete("tab");
  else url.searchParams.set("tab", name);
  replaceUrl(url);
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
  showPlaces(data.places ?? [], host, switched, Boolean(data.earlier));
  const key = JSON.stringify(data);
  if (key !== statusAt) {
    displayStatus(data);
    sampleTime = data.at * 1000;
    statusAt = key;
  }
  showSampleTime(data.stale);
  const previous = view.wanted;
  view.wanted = host;
  view.guessed = Boolean(data.earlier);
  followHost(host, previous, switched);
  refreshReports(host);
  refreshDirectives(host);
  refreshRepositories(host);
  if (!data.earlier) prepareOtherPlaces();
}

const statusRead = createCurrentRead({
  screen: SCREEN, key: "status", message: error => error.message, target: null, kept: true, keptLoading: keptLoading("process-loopの状況を取得中"),
  read: async (_target, {signal, opening, kept}) => {
    const response = await recoverRead(SCREEN, placeUrl("status", view.selected), {
      signal, fresh: !opening, kept, urgent: opening, prompt: view.switching !== null,
    });
    if (!response.ok) {
      const body = await response.json().catch(() => null);
      if (view.wanted === null && !view.switching && body?.places) showPlaces(body.places, body.host, false);
      throw placeFailure(response, view.selected ?? view.wanted, `オーケストレーターの状況を取得できません（HTTP ${response.status}）。`);
    }
    return response.json();
  },
  show: (data, {kept: earlier}) => {
    if (earlier && view.switching) return;
    contentShown(SCREEN, {kept: earlier});
    if (earlier) {
      applyStatus({...data, earlier}, false);
      return;
    }
    const switched = view.switching !== null;
    if (switched) endSwitching();
    kept.set(`status ${data.host ?? ""}`, data);
    applyStatus(data, switched);
  },
  failureKind: () => view.switching ? "restricted" : "temporary",
  refuse: error => {
    const requested = view.selected;
    view.selected = view.switching.selection;
    writePlaceUrl();
    const name = view.names.get(requested);
    restorePlace();
    setUpdateError(SCREEN, "place", `${name}へ切り替えられません。${error.message}`, () => selectPlace(requested), {check: error.check});
  },
  beforeNotice: () => {
    showSampleTime(true);
    const host = view.selected ?? view.wanted;
    if (!view.names.size) view.wanted = null;
    failReports();
    failDirectives();
    failDrain();
    repositoriesUnavailable(host);
    loadIfEmpty();
  },
});

function refreshStatus() {
  if (!document.hidden) void statusRead.refresh();
}

let updatedAt = 0;
function update() {
  updatedAt = Date.now();
  refreshStatus();
  void refresh();
}

document.addEventListener("atk-screen-change", event => {
  if (event.detail !== SCREEN) return;
  if (view.wanted === null) restorePlaceFromUrl();
  keepTail();
  loadOlderNearTop();
  update();
});

setInterval(() => {
  if (document.body.dataset.screen === SCREEN || Date.now() - updatedAt >= BACKGROUND_REFRESH_MS) update();
}, REFRESH_MS);

resyncWhenVisible(() => { if (document.body.dataset.screen === SCREEN) update(); }, {focus: false});

const OBSERVED = {"loop-status": "status", "loop-reports": "reports", "loop-directives": "directives", "loop-repositories": "repositories"};
document.addEventListener("atk-observation", ({detail}) => {
  if (detail.kind === "resync") {
    if (view.wanted === null) return;
    refreshRepositories(view.wanted, true);
    for (const host of view.names.keys()) {
      if (host !== view.wanted) for (const kind of KEPT_KINDS) void prepare(kind, host, {fresh: true});
    }
    return;
  }
  const kind = OBSERVED[detail.kind];
  if (kind && detail.host !== undefined && detail.host !== view.wanted && view.names.has(detail.host)) {
    if (kind === "status" && view.switching && detail.host === view.selected) refreshStatus();
    void prepare(kind, detail.host, {fresh: true});
    return;
  }
  if (detail.kind === "loop-log") void refresh();
  if (kind === "reports") refreshReports(view.wanted);
  if (kind === "directives") refreshDirectives(view.wanted);
  if (kind === "repositories" && view.wanted !== null) refreshRepositories(view.wanted, true);
  if (kind === "status") refreshStatus();
});
window.addEventListener("popstate", () => {
  restoreTabFromUrl();
  restorePlaceFromUrl();
});
registerScreen(SCREEN, {init: () => {
  restoreTabFromUrl();
  update();
}});
