import {formatDisplayTime} from "./common.js";
import {createCurrentRead} from "./current_read.js";
import {REFRESH_SIZE, SCREEN, decidedHost, fetchPage, isReading, keepOpeningTranscript, keepTranscript, keptFor, keptLoading, tabTops, view} from "./process_loop_places.js";
import {renderSessionEvent} from "./session_event.js";

const scroller = document.getElementById("process-loop-app");
const transcript = document.getElementById("process-loop-transcript");
const logState = document.getElementById("process-loop-log-state");
let stale = false;

export function showLogState(previous = stale) {
  stale = Boolean(previous);
  logState.hidden = transcript.hidden || !stale;
}

const FOLLOW_TAIL_PX = 48;
const LOAD_AHEAD_PX = 400;
let before = null;
let rendered = 0;
let newest = null;
let shownHost = null;
let mismatchRetried = false;
let unread = false;
let followingTail = true;
let lastScrollTop = 0;

const AUDIT_ITEM = /^- \[audit-\d+\] .*$/gm;
const AUDIT_QUIET = "伝言は無い。";
const ITEM = /^- /m;

const USER_INSTRUCTION = /^- \[msg-[^\]]+\] ユーザーの指示（[^）]*）: ([\s\S]*?)(?=\n {2}- (?:受領時の操作: |(?:前のバージョンが残した)?続けて守る指示。|送り手の注記|\[msg-)|\n- \[|\n<\/|$(?![\s\S]))/gm;

const USER_WI = /^- \[(?:awi|uwi)-[^\]]+\] ユーザーが([AU]WI \S+?\.md)（[^）]*）(を登録した|にコメントした|に回答した)。/gm;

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
    if (event.kind === "injected") {
      const said = event.text ?? "";
      const texts = [
        ...Array.from(said.matchAll(USER_INSTRUCTION), ([, text]) => text),
        ...Array.from(said.matchAll(USER_WI), ([, wi, action]) => wi + action),
      ];
      for (const text of texts) {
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

function showNotice(text) {
  const notice = document.createElement("p");
  notice.className = "empty-state";
  notice.textContent = text;
  transcript.replaceChildren(notice);
}

const placeName = host => view.names.get(host) ?? (host || "serveのホスト");
const showLoading = host => showNotice(`${placeName(host)}の発話を読み込んでいます。`);

function showSwitching(host) {
  showLogState(false);
  shownHost = null;
  followingTail = true;
  tabTops.log = 0;
  before = null;
  newest = null;
  if (host === view.selected) showLoading(host);
  else showNotice(`スーパーバイザーのホストが${placeName(host)}へ替わったため、発話を読み直しています。`);
}

function switchHost(host) {
  mismatchRetried = false;
  unread = false;
  const page = keptFor("transcript", host);
  if (!page) {
    showSwitching(host);
    loadLatest();
    return;
  }
  latestRead.leave();
  showLatest(page);
  loadOlderNearTop();
  void refresh();
}

function acceptable(page) {
  return decidedHost() === null || (page.host ?? "") === decidedHost();
}

function showLatest(page) {
  showLogState(Boolean(page.stale));
  rendered = 0;
  transcript.replaceChildren(renderEvents(page.events));
  if (!page.events.length) {
    const empty = document.createElement("p");
    empty.className = "empty-state";
    empty.textContent = "オーケストレーターの発話はまだありません。";
    transcript.append(empty);
  }
  before = page.before;
  shownHost = page.host ?? "";
  olderRead.adopt(shownHost);
  tailRead.adopt(shownHost);
  newest = page.events.at(-1)?.position ?? null;
  followingTail = true;
  tabTops.log = 0;
  followTail();
}

const latestRead = createCurrentRead({
  screen: SCREEN, key: "transcript", message: error => error.message, kept: true,
  keptLoading: keptLoading("オーケストレーターの発話を取得中"),
  read: async (_target, {signal, opening, kept}) => {
    const fresh = !opening || unread;
    if (!kept) unread = false;
    const page = await fetchPage(null, {signal, fresh, kept});
    if (!kept) unread = isReading(page);
    return page;
  },
  notYetRead: page => {
    if (isReading(page) && shownHost === null && acceptable(page)) showLoading(page.host);
    return isReading(page);
  },
  show: (page, {kept}) => {
    if (kept) {
      if (view.wanted === null || (page.host ?? "") === view.wanted) showLatest(page);
      return;
    }
    if (!acceptable(page)) {
      showSwitching(view.wanted);
      if (mismatchRetried) return;
      mismatchRetried = true;
      void latestRead.refresh();
      return;
    }
    mismatchRetried = false;
    keepTranscript(page.host ?? "", page);
    keepOpeningTranscript(page.host ?? "");
    showLatest(page);
    loadOlderNearTop();
  },
  beforeNotice: () => {
    if (shownHost === null) showNotice("発話を取得できません。");
  },
  onBusy: ({reading}) => {
    if (reading || unread) transcript.setAttribute("aria-busy", "true");
    else transcript.removeAttribute("aria-busy");
  },
});

function loadLatest() {
  olderRead.leave();
  tailRead.leave();
  void latestRead.open("latest");
}

function leavesShownHost(page) {
  const host = page.host ?? "";
  if (host === shownHost && acceptable(page)) return false;
  const wanted = decidedHost() ?? host;
  if (wanted !== shownHost) switchHost(wanted);
  return true;
}

const olderRead = createCurrentRead({
  screen: SCREEN, key: "older", message: error => error.message,
  read: (_target, {signal}) => fetchPage(before, {host: shownHost, signal, fresh: true}),
  notYetRead: isReading,
  show: page => {
    if (leavesShownHost(page) || transcript.hidden) return;
    const height = scroller.scrollHeight;
    transcript.prepend(renderEvents(page.events));
    scroller.scrollTop += scroller.scrollHeight - height;
    before = page.before;
    if (needsOlder()) void olderRead.refresh();
  },
});

const tailRead = createCurrentRead({
  screen: SCREEN, key: "refresh", message: error => error.message,
  read: (_target, {signal}) => fetchPage(null, {limit: REFRESH_SIZE, after: newest, signal, fresh: true}),
  notYetRead: page => isReading(page) && (page.host ?? "") === shownHost && acceptable(page),
  show: page => {
    if (leavesShownHost(page)) return;
    showLogState(Boolean(page.stale));
    const fresh = page.events;
    if (!fresh.length || (newest && !page.joined && !followingTail)) {
      const kept = keptFor("transcript", shownHost);
      if (kept && Boolean(kept.stale) !== stale) {
        kept.stale = stale;
        keepOpeningTranscript(shownHost);
      }
      return;
    }
    if (!newest || !page.joined) {
      loadLatest();
      return;
    }
    transcript.querySelector(":scope > .empty-state")?.remove();
    transcript.append(renderEvents(fresh));
    keepTranscript(shownHost, page);
    keepOpeningTranscript(shownHost);
    newest = fresh.at(-1).position;
    if (followingTail) followTail();
  },
});

export async function refresh() {
  if (document.hidden) return;
  await latestRead.settled();
  // 控えた発話を出している間にサーバーが読み終えたら、控えでなく応答の全体で描き直す。 pyfltr: allow-comment(判断の理由)
  if (shownHost !== null && !unread) void tailRead.refresh();
  // 画面を開く時は続けて2回呼ばれる。もう1回読むと、描き直しで、さかのぼって読んでいる所から末尾へ戻る。
  // pyfltr: allow-comment(判断の理由)
  else if (latestRead.reading) return;
  else if (latestRead.target) void latestRead.refresh();
  else loadLatest();
}

export function keepTail() {
  if (followingTail) followTail();
}

export function followHost(host, previous, switched) {
  if (shownHost !== host && (shownHost !== null || switched || (previous !== null && previous !== host))) switchHost(host);
}

export function loadIfEmpty() {
  if (shownHost === null && !latestRead.reading) void refresh();
}

function followTail() {
  if (transcript.hidden) return;
  scroller.scrollTop = scroller.scrollHeight;
  lastScrollTop = scroller.scrollTop;
  followingTail = true;
}

function trackTail() {
  if (transcript.hidden) return;
  if (scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= FOLLOW_TAIL_PX) followingTail = true;
  else if (scroller.scrollTop < lastScrollTop) followingTail = false;
  lastScrollTop = scroller.scrollTop;
}

function needsOlder() {
  return !transcript.hidden && before && document.body.dataset.screen === SCREEN && scroller.scrollTop <= LOAD_AHEAD_PX;
}

export function loadOlderNearTop() {
  if (needsOlder() && !olderRead.reading) void olderRead.refresh();
}

scroller.addEventListener("scroll", trackTail, {passive: true});
scroller.addEventListener("scroll", loadOlderNearTop, {passive: true});
const tailKeeper = new ResizeObserver(() => {
  if (followingTail && document.body.dataset.screen === SCREEN) followTail();
});
tailKeeper.observe(scroller);
tailKeeper.observe(transcript);
