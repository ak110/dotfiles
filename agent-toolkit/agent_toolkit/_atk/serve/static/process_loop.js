import {BASE_PATH, formatDisplayTime, recordUpdateSuccess, recoverRead, setDisplayedReadError} from "./common.js";
import {renderSessionEvent} from "./session_event.js";
import {registerScreen} from "./shell.js";

// process-loop画面。歴代のオーケストレーターの発話を古い順に並べ、初回は最新のページを最下部から見せ、上へ読み進めた時に古いページを足す。  // pyfltr: allow-comment
const SCREEN = "process-loop";
const PAGE_SIZE = 200;
// オーケストレーターは画面の外で発話を足すため、画面を開いている間は最新の発話をこの間隔で読み足す。  // pyfltr: allow-comment
const REFRESH_MS = 10_000;
const REFRESH_SIZE = 50;
const FOLLOW_TAIL_PX = 48;
// 先頭からこの距離以内まで読み進めたら、古いページを読み足す。  // pyfltr: allow-comment
const LOAD_AHEAD_PX = 400;
const scroller = document.getElementById("process-loop-app");
const transcript = document.getElementById("process-loop-transcript");
const stopped = document.getElementById("process-loop-stopped");
let before = null;
let loading = false;
let generation = 0;
let rendered = 0;
let newest = null;
let refreshing = false;

async function fetchPage(cursor, limit = PAGE_SIZE) {
  const query = new URLSearchParams({limit: String(limit)});
  if (cursor) query.set("before", cursor);
  const response = await recoverRead(SCREEN, `${BASE_PATH}/api/process-loop/transcript?${query}`);
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(body?.error ?? `オーケストレーターの発話を取得できません（HTTP ${response.status}）。`);
  }
  return response.json();
}

function renderEvents(events) {
  const fragment = document.createDocumentFragment();
  for (const event of events) {
    fragment.append(renderSessionEvent(event, rendered++, {formatTime: formatDisplayTime, scope: transcript}));
  }
  return fragment;
}

function showPage(page) {
  before = page.before;
  stopped.hidden = page.running;
}

async function loadLatest() {
  const current = ++generation;
  loading = true;
  transcript.setAttribute("aria-busy", "true");
  try {
    const page = await fetchPage(null);
    if (current !== generation) return;
    rendered = 0;
    transcript.replaceChildren(renderEvents(page.events));
    if (!page.events.length) {
      const empty = document.createElement("p");
      empty.className = "empty-state";
      empty.textContent = "オーケストレーターの発話はまだありません。";
      transcript.append(empty);
    }
    showPage(page);
    newest = page.events.at(-1)?.position ?? null;
    recordUpdateSuccess(SCREEN, "transcript");
    scroller.scrollTop = scroller.scrollHeight;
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
  loading = true;
  try {
    const page = await fetchPage(before);
    if (current !== generation) return;
    // 足した分だけ下へずらし、読んでいる発話を画面の同じ位置に保つ。  // pyfltr: allow-comment
    const height = scroller.scrollHeight;
    transcript.prepend(renderEvents(page.events));
    scroller.scrollTop += scroller.scrollHeight - height;
    showPage(page);
    recordUpdateSuccess(SCREEN, "older");
  } catch (error) {
    if (current === generation) setDisplayedReadError(SCREEN, "older", error.message, loadOlder);
    return;
  } finally {
    if (current === generation) loading = false;
  }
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
  if (loading || refreshing || document.hidden || document.body.dataset.screen !== SCREEN) return;
  const current = generation;
  refreshing = true;
  try {
    const page = await fetchPage(null, REFRESH_SIZE);
    if (current !== generation || loading) return;
    stopped.hidden = page.running;
    const fresh = page.events.filter(event => isNewer(event.position));
    if (!fresh.length) return;
    // 空の表示から初めて発話が届いた時と、前回から読み足しの件数を超えて増えた時は、  // pyfltr: allow-comment
    // 初回と同じく最新のページから読み直し、古い側を読む位置を保存する。  // pyfltr: allow-comment
    if (!newest || (fresh.length === page.events.length && page.before)) {
      void loadLatest();
      return;
    }
    const following = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= FOLLOW_TAIL_PX;
    transcript.querySelector(":scope > .empty-state")?.remove();
    transcript.append(renderEvents(fresh));
    newest = fresh.at(-1).position;
    if (following) scroller.scrollTop = scroller.scrollHeight;
    recordUpdateSuccess(SCREEN, "refresh");
  } catch (error) {
    if (current === generation) setDisplayedReadError(SCREEN, "refresh", error.message, refresh);
  } finally {
    refreshing = false;
  }
}

function loadOlderNearTop() {
  if (loading || !before || document.body.dataset.screen !== SCREEN) return;
  if (scroller.scrollTop <= LOAD_AHEAD_PX) void loadOlder();
}

scroller.addEventListener("scroll", loadOlderNearTop, {passive: true});
// 画面を開くたびに（最初に開いた時も含む）最新のページから読み直す。  // pyfltr: allow-comment
document.addEventListener("atk-screen-change", event => {
  if (event.detail === SCREEN) void loadLatest();
});

setInterval(() => void refresh(), REFRESH_MS);

registerScreen(SCREEN, {init() {}});
