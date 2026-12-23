import {formatDisplayTime, recordUpdateSuccess, setDisplayedReadError, setUpdateError} from "./common.js";
import {PAGE_SIZE, REFRESH_SIZE, SCREEN, fetchPage, keepTranscript, keptFor, tabTops, view} from "./process_loop_places.js";
import {renderSessionEvent} from "./session_event.js";

// 歴代のオーケストレーターの発話を古い順に並べ、初回は最新のページを最下部から見せ、上へ読み進めた時に古いページを足す。  // pyfltr: allow-comment
const scroller = document.getElementById("process-loop-app");
const transcript = document.getElementById("process-loop-transcript");
const FOLLOW_TAIL_PX = 48;
// 先頭からこの距離以内まで読み進めたら、古いページを読み足す。  // pyfltr: allow-comment
const LOAD_AHEAD_PX = 400;
let before = null;
let loading = false;
let generation = 0;
let rendered = 0;
let newest = null;
// pyfltr: allow-comment 表示中の発話を読んだホスト（serveのホストは空文字列）。発話の位置とbeforeはこのホストの記録の中の位置である。
let shownHost = null;
// pyfltr: allow-comment 読みたいホストと違うホストの応答が続いた時は、すぐの読み直しを1回に限り、以降は10秒ごとの更新で読み直す。
let mismatchRetried = false;
// pyfltr: allow-comment 同じURLの読み取りは進行中の応答を共有するため、ホストが替わったら旧ホストへの読み取りを中止して新しい要求を出す。
let pageReads = new AbortController();
let refreshing = false;
// 最新の発話へ追従しているか。状況欄や通知の表示で発話の欄の高さが変わっても、ユーザーが上へ戻すまで追従を保つ。  // pyfltr: allow-comment
let followingTail = true;
let lastScrollTop = 0;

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
  const name = view.names.get(host) ?? (host || "serveのホスト");
  notice.textContent = host === view.selected
    ? `${name}の発話を読み込んでいます。`
    : `スーパーバイザーのホストが${name}へ替わったため、発話を読み直しています。`;
  transcript.replaceChildren(notice);
}

function switchHost(host) {
  mismatchRetried = false;
  pageReads.abort();
  pageReads = new AbortController();
  const page = keptFor("transcript", host);
  if (!page) {
    showSwitching(host);
    void loadLatest();
    return;
  }
  generation += 1;
  setUpdateError(SCREEN, "older");
  loading = refreshing = false;
  transcript.removeAttribute("aria-busy");
  showLatest(page);
  loadOlderNearTop();
  void refresh();
}

// pyfltr: allow-comment 状況欄のホストが未取得の間は、サーバーが選んだホストの応答を採る。
function acceptable(page) {
  return view.wanted === null || (page.host ?? "") === view.wanted;
}

function showLatest(page) {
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
  followingTail = true;
  tabTops.log = 0;
  followTail();
}

async function loadLatest() {
  const current = ++generation;
  // pyfltr: allow-comment 前の表示の続きを読む再取得を残すと、読み直した発話へ重ねて足す。
  setUpdateError(SCREEN, "older");
  loading = true;
  refreshing = false;
  transcript.setAttribute("aria-busy", "true");
  try {
    const page = await fetchPage(null, {signal: pageReads.signal});
    if (current !== generation) return;
    // pyfltr: allow-comment 状況欄が示すホストと違うホストの応答は採らず、読み直し中の表示のまま読みたいホストで読み直す。
    if (!acceptable(page)) {
      showSwitching(view.wanted);
      if (!mismatchRetried) {
        mismatchRetried = true;
        queueMicrotask(() => void loadLatest());
      }
      return;
    }
    mismatchRetried = false;
    keepTranscript(page.host ?? "", page);
    showLatest(page);
    recordUpdateSuccess(SCREEN, "transcript");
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

// pyfltr: allow-comment 表示中のホストへ足せない応答なら真を返す。表示するホストが替わっていれば、新しいホストの発話へ替える。
function leavesShownHost(page) {
  const host = page.host ?? "";
  if (host === shownHost && acceptable(page)) return false;
  if ((view.wanted ?? host) !== shownHost) switchHost(view.wanted ?? host);
  return true;
}

async function loadOlder() {
  const current = generation;
  let page;
  loading = true;
  try {
    page = await fetchPage(before, {host: shownHost, signal: pageReads.signal});
  } catch (error) {
    if (current === generation) {
      loading = false;
      setDisplayedReadError(SCREEN, "older", error.message, loadOlder);
    }
    return;
  }
  if (current !== generation) return;
  loading = false;
  if (leavesShownHost(page)) return;
  // 足した分だけ下へずらし、読んでいる発話を画面の同じ位置に保つ。  // pyfltr: allow-comment
  if (transcript.hidden) return;
  const height = scroller.scrollHeight;
  transcript.prepend(renderEvents(page.events));
  scroller.scrollTop += scroller.scrollHeight - height;
  showPage(page);
  recordUpdateSuccess(SCREEN, "older");
  loadOlderNearTop();
}

export async function refresh() {
  if (loading || refreshing || document.hidden) return;
  // pyfltr: allow-comment 読みたいホストの応答をまだ採れていなければ、差分でなく最新のページから読み直す。
  if (shownHost === null) {
    void loadLatest();
    return;
  }
  const current = generation;
  refreshing = true;
  try {
    const page = await fetchPage(null, {limit: REFRESH_SIZE, after: newest, signal: pageReads.signal});
    if (current !== generation || loading) return;
    if (leavesShownHost(page)) return;
    // pyfltr: allow-comment 新しい発話が無くても取得は成功しているため、前の失敗の表示を消す。
    recordUpdateSuccess(SCREEN, "refresh");
    const fresh = page.events;
    if (!fresh.length) return;
    // 空の表示から初めて発話が届いた時と、前回から読み足しの件数を超えて増えた時は、  // pyfltr: allow-comment
    // 初回と同じく最新のページから読み直し、古い側を読む位置を保存する。  // pyfltr: allow-comment
    if (newest && !page.joined && !followingTail) return;
    if (!newest || !page.joined) {
      void loadLatest();
      return;
    }
    transcript.querySelector(":scope > .empty-state")?.remove();
    transcript.append(renderEvents(fresh));
    keepTranscript(shownHost, page);
    newest = fresh.at(-1).position;
    if (followingTail) followTail();
  } catch (error) {
    if (current === generation) setDisplayedReadError(SCREEN, "refresh", error.message, refresh);
  } finally {
    if (current === generation) refreshing = false;
  }
}

export function keepTail() {
  if (followingTail) followTail();
}

// pyfltr: allow-comment 状況欄が示すホストが替わり発話のホストと違えば、読み込み中の旧ホストの応答を待たずに発話を読み直す。
export function followHost(host, previous) {
  if (shownHost !== host && (shownHost !== null || (previous !== null && previous !== host))) switchHost(host);
}

export function loadIfEmpty() {
  if (shownHost === null && !loading) void loadLatest();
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

export function loadOlderNearTop() {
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
