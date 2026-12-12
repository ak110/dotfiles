import {BASE_PATH, formatDisplayTime, identifierElement, recordUpdateSuccess, recoverRead, setDisplayedReadError, textWithIdentifiers} from "./common.js";
import {renderSessionEvent} from "./session_event.js";
import {registerScreen} from "./shell.js";
import "./process_loop_intervene.js";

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
// 最新の発話へ追従しているか。状況欄や通知の表示で発話の欄の高さが変わっても、ユーザーが上へ戻すまで追従を保つ。  // pyfltr: allow-comment
let followingTail = true;
let lastScrollTop = 0;

const statusSummary = document.getElementById("process-loop-status-summary");
const diagnostics = document.getElementById("process-loop-diagnostics");
const overview = document.getElementById("process-loop-overview");
const historySelect = document.getElementById("process-loop-history");
const reportBody = document.getElementById("process-loop-report");
const reportState = document.getElementById("process-loop-report-state");
const overviewButton = document.getElementById("process-loop-overview-button");
const logButton = document.getElementById("process-loop-log-button");
const statusAtText = document.getElementById("process-loop-status-at");
const UNKNOWN = "未確認";
const SUPERVISOR_STOPPED = "スーパーバイザーの停止";
const ORCHESTRATOR_STOPPED = "オーケストレーターの停止";
const amount = value => value == null ? UNKNOWN : `${value}件`;
let statusPending = false;
let statusAt = null;

function displayWindows(windows) {
  const metrics = [
    ["採用（通常AWI）", "adopted_regular"],
    ["採用（マージ用AWIを含む）", "adopted"],
    ["統合済み（観測待ち）", "observation"],
    ["新規", "added"],
    ["交代", "rotations"],
  ];
  document.getElementById("process-loop-windows").replaceChildren(...metrics.map(([name, key]) => {
    const row = document.createElement("tr");
    const label = document.createElement("th");
    label.scope = "row";
    label.textContent = name;
    row.append(label);
    for (const values of windows) row.insertCell().textContent = amount(values[key]);
    return row;
  }));
}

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

// pyfltr: allow-comment 一目で判断に使う値だけを要点の行へ出し、残りは「内訳」へ畳んで欄の縦幅を抑える。
function displayStatus(data) {
  statusAtText.replaceChildren("集計 ", identifierElement(formatDisplayTime(data.at * 1000)));
  const recent = data.windows[0];
  const reason = data.reason;
  // 開いてすぐ、レーンが動いているかと自分の対応が要るかを読めるよう、この2つを要点の先頭に置く。  // pyfltr: allow-comment
  // pyfltr: allow-comment 確かめられない要因は内訳の各欄が「未確認」と示すため並べず、該当する要因が無い時に「なし」と言い切らないことだけを示す。
  // pyfltr: allow-comment スーパーバイザーが止まっている間は他の要因を確かめられないため、停止と起動の手だけを示す。
  // pyfltr: allow-comment 旧版のホストの集計は要打ち手に回答待ちのUWIを含むため、件数の欄と重ねないよう外す。
  const entries = Object.entries(data.actions).filter(([name]) => name !== "回答待ちのUWI");
  // pyfltr: allow-comment スーパーバイザーの失敗が続く操作は、通知から開いた時に理由と打てる手を読めるよう先頭に置く。
  const reportedFailures = data.failures ?? [];
  const automaticChecks = reportedFailures.filter(failure => failure.automatic_check);
  const failures = reportedFailures.filter(failure => !failure.automatic_check).map(failure => {
    const detail = [failure.since == null ? null : `${formatDisplayTime(failure.since * 1000)}から`, failure.shown || null].filter(Boolean);
    const host = data.host && failure.hint?.startsWith("atk wi process-loop logs") ? `${data.host} で ` : "";
    return `${failure.label}の失敗（${detail.join("、")}）` + (failure.hint ? `：${host}${failure.hint}` : "");
  });
  const supervisorStopped = data.actions[SUPERVISOR_STOPPED] === true;
  // pyfltr: allow-comment オーケストレーターの起動や稼働の失敗の行が既に同じ状態を示す時は、「停止」を重ねて出さない。
  const orchestratorExplained = supervisorStopped || (data.failures ?? []).some(failure => failure.orchestrator);
  const actions = entries.filter(([name, active]) => active && !(orchestratorExplained && name === ORCHESTRATOR_STOPPED))
    .map(([name]) => name === SUPERVISOR_STOPPED ? `${name}（atk wi process-loop run で起動）` : name);
  const lines = [...failures, ...actions];
  const unconfirmed = !supervisorStopped && entries.some(([, active]) => active == null);
  const summary = statusPairs([
    ["稼働中のレーン", data.lanes == null ? UNKNOWN : `${data.lanes}本`],
    ["要打ち手", lines[0] || (unconfirmed ? UNKNOWN : "なし")],
    ["処理可能なWI", amount(data.ready)],
    ["回答待ちのUWI", amount(data.unanswered)],
    ["採用（通常AWI・30分）", amount(recent.adopted_regular)],
    ["着手できる通常のAWI", amount(data.ready_regular)],
  ]);
  summary[1].classList.toggle("process-loop-status-attention", lines.length > 0);
  // pyfltr: allow-comment 回答待ちのUWIは要打ち手に重ねず、件数の欄で強調する。
  summary[3].classList.toggle("process-loop-status-attention", data.unanswered > 0);
  if (lines.length) {
    summary[1].querySelector("dd").replaceChildren(...lines.map(line => {
      const item = document.createElement("span");
      item.className = "process-loop-status-failure";
      item.replaceChildren(...textWithIdentifiers(line));
      return item;
    }));
  }
  const groups = [["今の稼働", summary[0], summary[2], summary[5]], ["ユーザーの対応", summary[1], summary[3]], ["進み具合", summary[4]]];
  statusSummary.classList.toggle("has-failures", failures.length > 0);
  if (data.host) groups[0].push(...statusPairs([["スーパーバイザーのホスト", data.host]]));
  statusSummary.replaceChildren(...groups.map(([label, ...pairs]) => {
    const group = document.createElement("div");
    const heading = document.createElement("dt");
    heading.textContent = label;
    const content = document.createElement("dd");
    const values = document.createElement("dl");
    values.append(...pairs);
    content.append(values);
    group.append(heading, content);
    return group;
  }));
  displayWindows(data.windows);
  document.getElementById("process-loop-lanes").replaceChildren(...statusPairs([
    ["通常のレーンのWI", data.lanes === 0 ? "なし" : data.lane_wis == null ? UNKNOWN : data.lane_wis.map(amount).join("・") || "なし"],
    ["統合レーン", data.lanes === 0 ? "0本" : data.integration_lanes == null ? UNKNOWN : `${data.integration_lanes}本`],
    ["マージ用AWI ready", amount(data.merge?.ready)],
    ["マージ用AWI 保留", amount(data.merge?.hold)],
    ["マージ用AWI 処理中", amount(data.merge?.processing)],
    ["レーンを増やさない理由", reason ?
      `${reason.text}（${formatDisplayTime(reason.at * 1000)}、${reason.current == null ? UNKNOWN : reason.current ? "現在のレーン構成" : "古い記録"}）` : data.judgment_known ? "記録なし" : UNKNOWN],
  ]));
  const rows = [
    ["検証枠の待ち", data.pressure ? `${data.pressure[1]}件（${data.pressure[0]}枠、最長 ${Math.round(data.pressure[2])}秒）` : UNKNOWN],
    ["CPUの1分load", data.load ? `${data.load[0].toFixed(2)}（${data.load[1]}コア）` : UNKNOWN],
  ];
  for (const check of automaticChecks) {
    rows.push(["次の点検で確認", `${check.label}：${[check.shown, check.hint].filter(Boolean).join("。")}`]);
  }
  appendUsage(rows, data);
  diagnostics.replaceChildren(...statusPairs(rows));
}

function appendUsage(rows, data) {
  for (const [engine, guard] of Object.entries(data.usage)) {
    const protection = guard == null ? UNKNOWN : guard === false ? "保護による停止なし" : `停止：${guard}`;
    rows.push([`${engine}のサブスクリプション`, protection]);
  }
  for (const [stage, candidates] of Object.entries(data.alternatives)) {
    rows.push([`${stage}の起動候補（観測範囲）`, candidates == null ? UNKNOWN : candidates.join("、") || "なし"]);
  }
}

let reportHost = null;
let reportRequest = null;
let reports = [];
let logTop = 0;
let overviewTop = 0;

function showLog(log) {
  if (log === !transcript.hidden) return;
  if (log) overviewTop = scroller.scrollTop;
  else logTop = scroller.scrollTop;
  overview.hidden = log;
  transcript.hidden = !log;
  overviewButton.setAttribute("aria-pressed", String(!log));
  logButton.setAttribute("aria-pressed", String(log));
  scroller.scrollTop = log ? logTop : overviewTop;
  if (log && followingTail) followTail();
  if (log) loadOlderNearTop();
}
overviewButton.addEventListener("click", () => showLog(false));
logButton.addEventListener("click", () => showLog(true));

function renderReport() {
  // pyfltr: allow-comment serveが生HTMLを無効にして整形した本文だけを使う。
  reportBody.innerHTML = reports[historySelect.selectedIndex]?.html ?? "";
}
historySelect.addEventListener("change", renderReport);

function reportUnavailable() {
  reportState.hidden = false;
  reportState.textContent = reports.length ? "最新の報告を取得できません。前回取得した内容です。" : "報告を取得できません。";
}

async function refreshReports(host) {
  if (reportHost !== host) {
    reportRequest?.abort();
    reportHost = host;
    reports = [];
    historySelect.replaceChildren();
    historySelect.hidden = true;
    reportBody.replaceChildren();
    reportState.hidden = false;
    reportState.textContent = "取得中…";
  } else if (reportRequest && !reportRequest.signal.aborted) return;
  const request = new AbortController();
  reportRequest = request;
  try {
    const response = await recoverRead(SCREEN, `${BASE_PATH}/api/process-loop/reports`, {signal: request.signal});
    const data = await response.json();
    if (request.signal.aborted) return;
    if (!response.ok || (data.host ?? "") !== host || !Array.isArray(data.reports)) {
      reportUnavailable();
      return;
    }
    reportState.hidden = data.reports.length > 0;
    reportState.textContent = reportState.hidden ? "" : "まだ報告はありません。";
    if (JSON.stringify(reports) === JSON.stringify(data.reports)) return;
    const selected = historySelect.selectedIndex > 0 ? historySelect.value : null;
    reports = data.reports;
    historySelect.hidden = !reports.length;
    historySelect.replaceChildren(...reports.map((row, index) =>
      new Option(`${index ? "過去" : "最新"}　${formatDisplayTime(row.at * 1000)}`, `${row.session}:${row.at}`)));
    if (selected && [...historySelect.options].some(option => option.value === selected)) historySelect.value = selected;
    renderReport();
  } catch {
    if (!request.signal.aborted) reportUnavailable();
  } finally {
    if (reportRequest === request) reportRequest = null;
  }
}

async function refreshStatus() {
  if (statusPending || document.hidden) return;
  statusPending = true;
  try {
    const response = await recoverRead(SCREEN, `${BASE_PATH}/api/process-loop/status`);
    if (!response.ok) throw new Error(`オーケストレーターの状況を取得できません（HTTP ${response.status}）。`);
    const data = await response.json();
    if (`${data.at}:${data.host}` !== statusAt) {
      displayStatus(data);
      statusAt = `${data.at}:${data.host}`;
    }
    // pyfltr: allow-comment 状況欄が示すホストが替わり発話のホストと違えば、読み込み中の旧ホストの応答を待たずに発話を読み直す。
    const host = data.host ?? "";
    const previous = wantedHost;
    wantedHost = host;
    if (shownHost !== host && (shownHost !== null || (previous !== null && previous !== host))) switchHost(host);
    void refreshReports(host);
    recordUpdateSuccess(SCREEN, "status");
  } catch (error) {
    // pyfltr: allow-comment 状況欄のホストが分からない間は、古いホストに合わせず、サーバーが選んだホストの発話を採る。
    wantedHost = null;
    reportRequest?.abort();
    reportUnavailable();
    if (shownHost === null && !loading) void loadLatest();
    setDisplayedReadError(SCREEN, "status", error.message, refreshStatus);
  } finally {
    statusPending = false;
  }
}

async function fetchPage(cursor, limit = PAGE_SIZE) {
  const query = new URLSearchParams({limit: String(limit)});
  if (cursor) query.set("before", cursor);
  if (cursor) query.set("host", shownHost);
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
  logTop = 0;
  before = null;
  newest = null;
  const notice = document.createElement("p");
  notice.className = "empty-state";
  notice.textContent = `スーパーバイザーのホストが${host || "serveのホスト"}へ替わったため、発話を読み直しています。`;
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
    recordUpdateSuccess(SCREEN, "refresh");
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
  if (scroller.clientHeight) statusSummary.parentElement.style.setProperty("--loop-space", `${scroller.clientHeight}px`);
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

registerScreen(SCREEN, {init: update});
