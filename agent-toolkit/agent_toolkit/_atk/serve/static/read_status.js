import {NOTICE_DELAY_MS, SERVE_HOST, setBusy} from "./common.js";
import {resendUnansweredReads, sendWhenConnected} from "./connection_recovery.js";
import {keepResponse, keptResponse} from "./kept_reads.js";
import {focusScreenContent} from "./shell.js";
import {transportLost} from "./transport_recovery.js";

const updateErrors = new Map();
const shownScreens = new Set();
const updateStatus = document.getElementById("update-status");

let lastFocus;
let retryFocus;

function rememberRetryFocus() {
  const editor = lastFocus?.closest("[data-editor]");
  retryFocus = lastFocus && {node: lastFocus, id: lastFocus.id, slot: editor?.dataset.editor,
    index: editor ? [...editor.querySelectorAll("input, select, textarea, button, summary")].indexOf(lastFocus) : -1};
}

document.addEventListener("focusin", event => {
  if (updateStatus?.contains(event.target)) rememberRetryFocus();
  else lastFocus = event.target;
});

export function readFailure(status, kind) {
  if (kind === "unknown") return "unknown";
  if (status === 404) return "missing";
  if (!status || status >= 500 || [408, 429].includes(status)) return "temporary";
  return "restricted";
}

const retriesShown = new Map();

export function hostCheck(host) {
  return `${host}の電源とSSHの接続を確かめてください。`;
}

function updateAdvice(screen, shown) {
  const noticed = new Map([...shown].filter(([, item]) => item.check !== ""));
  if (!noticed.size) return "";
  // 種類だけの失敗はサーバーが知らせるため、ほかの失敗があれば、そちらの確かめ方を示す。 pyfltr: allow-comment(判断の理由)
  const outside = new Map([...noticed].filter(([key, item]) => key !== "sse" || !item.check));
  const errors = outside.size ? outside : noticed;
  const keys = [...errors.keys()];
  if (keys.includes("place")) return errors.get("place").check ?? "";
  const host = [...errors.values()].every(item => item.hosts) && [...new Set([...errors.values()].flatMap(item => item.hosts))].join("・");
  const [check, ...others] = new Set([...errors.values()].map(item => item.check));
  const next = transportLost ? "書きかけがあれば控えてから、画面を読み直してください。" : check && !others.length ? check : host ? hostCheck(host) :
    keys.every(key => key === "sync") ? "「再取得」を押して、表示される原因を確かめてください。" :
    `${SERVE_HOST}で「atk serve」が動いているか確かめてください。`;
  const stale = [...errors.values()].some(item => item.shown ?? shownScreens.has(screen));
  const state = stale ? "表示は最新でないことがあります。" : "まだ表示できていない内容があります。";
  return `${state}自動でやり直しています。続く時は、${next}`;
}

export function unansweredText(action, check) {
  return `${action}か確かめられません。${SERVE_HOST}から応答がありませんでした。${check}`;
}

export function withNextAction(reason, nextAction) {
  if (typeof nextAction !== "string" || !nextAction.trim()) return reason;
  return `${reason.replace(/[。.]$/, "")}。次の操作: ${nextAction}`;
}

export function requireAnswer(response) {
  if ([502, 503, 504].includes(response.status) && !response.headers.get("Content-Type")?.includes("json")) {
    throw new Error(`HTTP ${response.status}`);
  }
  return response;
}

// 失敗は数十ミリ秒で返ることがあり、そのまま戻すと、押せたのかが見えない。答えが届かない時や、失敗が知らせる時間に達して
// いない時は数十秒かかり、その間も押し直せないと、サーバーが戻ってもすぐ試せない。 pyfltr: allow-comment(判断の理由)
const RETRY_SHOWN_MIN_MS = 1000;
const RETRY_SHOWN_MAX_MS = 10_000;

async function runRetries(screen, retries) {
  const shown = {};
  retriesShown.set(screen, shown);
  renderUpdateStatus();
  const finished = Promise.allSettled(retries.map(async retry => retry()));
  await Promise.race([pause(RETRY_SHOWN_MAX_MS), Promise.all([pause(RETRY_SHOWN_MIN_MS), finished])]);
  if (retriesShown.get(screen) !== shown) return;
  retriesShown.delete(screen);
  renderUpdateStatus();
}

// 端末が通信を止めるため、画面が隠れている間は数えない。 pyfltr: allow-comment(外部制約)
let noticeTimer;

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  const now = Date.now();
  for (const errors of updateErrors.values()) {
    for (const item of errors.values()) item.noticeAt = now + NOTICE_DELAY_MS;
  }
  renderUpdateStatus();
  for (const history of readFailures.values()) {
    history.count = 0;
    history.since = now;
    retryReadNow(history);
  }
  for (const entry of [...displayedRetries.values()]) {
    entry.counts.clear();
    void entry.run();
  }
});

function renderUpdateStatus() {
  if (!updateStatus) return;
  const screen = document.body.dataset.screen;
  const now = Date.now();
  const errors = [...(updateErrors.get(screen) ?? [])];
  const noticed = new Map(errors.filter(([, item]) => item.noticeAt <= now));
  const failures = [...noticed.values()];
  if (!failures.length) retriesShown.delete(screen);
  const retrying = retriesShown.has(screen);
  clearTimeout(noticeTimer);
  if (failures.length < errors.length) {
    const next = Math.min(...errors.map(([, item]) => item.noticeAt).filter(at => at > now));
    noticeTimer = setTimeout(renderUpdateStatus, next - now);
  }
  const button = updateStatus.querySelector("button");
  const panel = document.getElementById(`screen-${screen}`);
  const dialog = [...document.querySelectorAll("dialog[open]:not([data-confirmation])")].at(-1);
  const anchor = panel?.querySelector(".app-header");
  const retryFocused = document.activeElement === button;
  if (dialog && updateStatus.parentElement !== dialog) dialog.prepend(updateStatus);
  if (!dialog && anchor && anchor.nextElementSibling !== updateStatus) anchor.after(updateStatus);
  setBusy(button, retrying);
  // 帯が出ている間だけ隠れる操作（利用枠の再取得）へも戻せるよう、先に帯を消す。 pyfltr: allow-comment(判断の理由)
  updateStatus.hidden = failures.length === 0;
  if (!failures.length && retryFocused) {
    const origin = retryFocus;
    const editor = origin?.slot && [...document.querySelectorAll("[data-editor]")]
      .find(node => node.dataset.editor === origin.slot);
    const target = origin?.node.isConnected ? origin.node :
      (origin?.id && document.getElementById(origin.id)) ??
      editor?.querySelectorAll("input, select, textarea, button, summary")[origin.index];
    if (target && !target.closest("[hidden]") && !target.disabled) target.focus({preventScroll: true});
    else focusScreenContent(screen);
  }
  if (retrying) delete updateStatus.dataset.tone;
  else updateStatus.dataset.tone = "warning";
  const status = updateStatus.querySelector("[data-update-message]");
  // 通信できない時は全ての読み取りが同時に失敗するため、場所を示す文のほかは1つにまとめる。
  // pyfltr: allow-comment(判断の理由)
  const located = failures.filter(item => item.located).map(item => item.message);
  const general = new Set(failures.filter(item => !item.located).map(item => item.message));
  const message = [...new Set(located), ...(general.size > 1 ? ["一部の情報を更新できません。"] : general)].join(" ");
  // 再取得の間も失敗の文を残す。短い文へ替えると、狭い幅で帯の行数が変わり、押したボタンが動く。
  // pyfltr: allow-comment(判断の理由)
  const progress = updateStatus.querySelector("[data-update-retrying]");
  const progressText = retrying ? "再取得しています。" : "";
  if (progress.textContent !== progressText) progress.textContent = progressText;
  if (status.textContent !== message) status.textContent = message;
  const advice = updateStatus.querySelector("[data-update-advice]");
  const guidance = failures.length ? updateAdvice(screen, noticed) : "";
  if (advice && advice.textContent !== guidance) advice.textContent = guidance;
  button.onclick = () => {
    if (retrying) return;
    rememberRetryFocus();
    for (const history of readFailures.values()) if (history.screen === screen) history.count = 0;
    // 処理中を示す上限まで待っても答えない要求は、サーバーが戻っても届かないことがあるため、送り直す。
    // pyfltr: allow-comment(判断の理由)
    resendUnansweredReads(screen, RETRY_SHOWN_MAX_MS);
    retryReadsNow(screen);
    void runRetries(screen, [...new Set(failures.map(item => item.retry))]);
  };
}

const dialogObserver = updateStatus && new MutationObserver(renderUpdateStatus);

export function observeUpdateStatusDialog(dialog) {
  dialogObserver?.observe(dialog, {attributes: true, attributeFilter: ["open"]});
}

for (const dialog of document.querySelectorAll("dialog")) observeUpdateStatusDialog(dialog);

export function recoveryDelay(failures) {
  return Math.min(30_000, 1500 * 2 ** Math.min(5, failures - 1));
}

const displayedRetries = new Map();

export function stopDisplayedRetry(screen, key) {
  const id = JSON.stringify([screen, key]);
  clearTimeout(displayedRetries.get(id)?.timer);
  displayedRetries.delete(id);
}

// `parts`は、1回の読み取りで読む複数の対象のうち失敗したもの。やり直しは1つにまとめ、回数は対象ごとに数える。
// pyfltr: allow-comment(判断の理由)
export function retryDisplayedRead(screen, key, retry, manual = retry, duringRetry, parts = [key]) {
  const id = JSON.stringify([screen, key]);
  const previous = displayedRetries.get(id)?.counts;
  const counts = new Map(parts.map(part => [part, (previous?.get(part) ?? 0) + 1]));
  stopDisplayedRetry(screen, key);
  async function perform(retrieve) {
    clearTimeout(entry.timer);
    try {
      await retrieve();
    } finally {
      if (displayedRetries.get(id) === entry) {
        entry.pending = null;
        entry.timer = setTimeout(run, delay);
      }
    }
  }
  function run(retrieve = retry) {
    if (displayedRetries.get(id) !== entry) return undefined;
    return entry.pending ??= perform(retrieve);
  }
  const delay = recoveryDelay(Math.min(...counts.values()));
  const entry = {counts, pending: null, run: () => run(), timer: setTimeout(run, delay)};
  displayedRetries.set(id, entry);
  return () => entry.pending && duringRetry ? duringRetry() : run(manual);
}

export function setDisplayedReadError(screen, key, message, retry, {manual = retry, duringRetry, parts = [{key, message}], ...notice} = {}) {
  const retryRead = retryDisplayedRead(screen, key, retry, manual, duringRetry, parts.map(part => part.key));
  setUpdateError(screen, key, message, retryRead, {...notice, parts});
}

export function setUpdateError(screen, key, message, retry, {shown, check, hosts, settle = false, parts = message ? [{key, message}] : []} = {}) {
  if (!updateErrors.has(screen)) updateErrors.set(screen, new Map());
  const errors = updateErrors.get(screen);
  for (const [id, item] of errors) if (item.read === key && !parts.some(part => part.key === id)) errors.delete(id);
  for (const part of parts) {
    const noticeAt = settle ? errors.get(part.key)?.noticeAt ?? Date.now() + NOTICE_DELAY_MS : 0;
    const located = part.key === "place" || part.key.startsWith("host:") || check === "";
    const failed = part.key.startsWith("host:") ? [part.key.slice("host:".length)] : hosts;
    errors.set(part.key, {read: key, message: part.message, retry, shown, check, hosts: failed, noticeAt, located});
  }
  if (!parts.length) stopDisplayedRetry(screen, key);
  renderUpdateStatus();
}

export function markShown(screen) {
  shownScreens.add(screen);
  renderUpdateStatus();
}

export function recordUpdateSuccess(screen, key) {
  shownScreens.add(screen);
  setUpdateError(screen, key);
}

document.addEventListener("atk-screen-change", renderUpdateStatus);

const reads = new Map();
const readFailures = new Map();

function retryReadNow(history) {
  history.next = Date.now();
  history.wake?.();
}

export function retryReadsNow(screen) {
  for (const history of readFailures.values()) {
    if (history.screen === screen) retryReadNow(history);
  }
}

// 押した操作が、自動のやり直しの後ろに並ばないよう、続いている読み取りを次の1回で終える。 pyfltr: allow-comment(判断の理由)
function hurryRead(key, read) {
  read.hurried = true;
  const history = readFailures.get(key);
  if (history) retryReadNow(history);
}

export function hurryReads(screen) {
  for (const [key, read] of reads) if (read.screen === screen) hurryRead(key, read);
}

export const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

// 所要の記録で、どのページのどの画面の読み取りが接続を使っていたかを見分ける。 pyfltr: allow-comment(判断の理由)
export const PAGE_ID = Math.random().toString(36).slice(2, 10);

function screenHeaders(screen) {
  return {"X-Atk-Page": PAGE_ID, "X-Atk-Screen": screen, ...(isHiddenRead(screen) ? {"X-Atk-Hidden-Screen": "1"} : {})};
}

// HTTP/1.1では同じサイトへの接続が6本までで、更新通知も1本を使う。遅い読み取りが残りを埋めると、押して開いたWIが空きを待つ。
// 画面を切り替えても送った読み取りは接続を使い続けるため、表示中の画面の分も数えて本数を限る。 pyfltr: allow-comment(外部制約)
const READS_AT_ONCE = 2;
const readsInTurn = new Set();
const waitingTurns = new Set();
let turnChanged = Promise.withResolvers();

function wakeWaitingReads() {
  turnChanged.resolve();
  turnChanged = Promise.withResolvers();
}

document.addEventListener("atk-screen-change", wakeWaitingReads);

// WIの参照は、どの画面でもその上のダイアログに出る。 pyfltr: allow-comment(判断の理由)
function isHiddenRead(screen) {
  if (screen === "wi" && document.querySelector(".wi-reference-layer dialog[open]")) return false;
  return screen !== document.body.dataset.screen;
}

function mustWaitTurn(screen) {
  const others = [...readsInTurn];
  const full = others.length >= READS_AT_ONCE;
  if (isHiddenRead(screen)) {
    return full || others.some(other => isHiddenRead(other.screen)) || [...waitingTurns].some(waiting => !isHiddenRead(waiting.screen));
  }
  // 前の画面の遅い読み取りが残っていても、表示中の画面の1本目は待たせない。 pyfltr: allow-comment(判断の理由)
  return full && others.some(other => other.screen === screen);
}

async function takeReadTurn(screen, urgency, signal) {
  // 隠れた画面の先読みも「開く」読み取りになるため、表示中の画面の分だけを先に送る。 pyfltr: allow-comment(判断の理由)
  const goesFirst = () => urgency.urgent && !isHiddenRead(screen);
  const turn = {screen};
  try {
    while (!goesFirst() && mustWaitTurn(screen)) {
      waitingTurns.add(turn);
      await turnChanged.promise;
      signal?.throwIfAborted();
    }
    readsInTurn.add(turn);
  } finally {
    if (waitingTurns.delete(turn)) wakeWaitingReads();
  }
  return () => {
    readsInTurn.delete(turn);
    wakeWaitingReads();
  };
}

async function sendRead(screen, url, {signal, headers, urgency = {}, ...options} = {}, timeoutMs = 45_000) {
  const endTurn = await takeReadTurn(screen, urgency, signal);
  try {
    return await sendWhenConnected(async (resumed, transportHeaders) => {
      const requestedAt = Date.now();
      const response = await fetch(url, {
        ...options, headers: {...headers, ...screenHeaders(screen), ...transportHeaders},
        signal: AbortSignal.any([AbortSignal.timeout(timeoutMs), resumed, ...(signal ? [signal] : [])]),
      });
      await response.clone().arrayBuffer().catch(() => resumed.throwIfAborted());
      if (response.ok) keepResponse(url, response.clone(), requestedAt);
      return response;
    }, signal, screen);
  } finally {
    endTurn();
  }
}

export function recoverRead(screen, url, options = {}, timeoutMs = 45_000) {
  const {signal, fresh, kept, prompt, urgent = false, ...requestOptions} = options;
  if (kept) return keptResponse(url);
  if (signal?.aborted) return Promise.reject(signal.reason);
  const headers = new Headers(options.headers);
  headers.delete("X-Atk-Request-Id");
  const key = JSON.stringify([screen, url, options.method ?? "GET", options.body, [...headers], timeoutMs]);
  let read = reads.get(key);
  if (read && prompt) hurryRead(key, read);
  if (read && urgent && !read.urgency.urgent) {
    read.urgency.urgent = true;
    wakeWaitingReads();
  }
  if (read && fresh) {
    return read.finished.then(() => recoverRead(screen, url, {...requestOptions, prompt, urgent, signal}, timeoutMs));
  }
  if (!read) {
    read = {screen, clients: new Set(), controller: new AbortController(), urgency: {urgent}};
    reads.set(key, read);
    const deliver = (error, response) => {
      if (reads.get(key) === read) reads.delete(key);
      const waiting = [...read.clients];
      const responses = response && waiting.map((_, index) => index ? response.clone() : response);
      waiting.forEach((client, index) => client(error, responses?.[index]));
    };
    const perform = async () => {
      let failure;
      // やめた読み取りの失敗を、後の別の中断の続きとして数えない。 pyfltr: allow-comment(判断の理由)
      if (prompt || readFailures.get(key)?.next < Date.now() - NOTICE_DELAY_MS) readFailures.delete(key);
      for (let attempt = 1; ; attempt += 1) {
        const history = readFailures.get(key);
        const wait = (history?.next ?? 0) - Date.now();
        if (wait > 0) {
          await new Promise(resolve => {
            history.wake = resolve;
            setTimeout(resolve, wait);
          });
        }
        read.controller.signal.throwIfAborted();
        try {
          const response = await sendRead(screen, url, {...requestOptions, urgency: read.urgency, signal: read.controller.signal}, timeoutMs);
          if (response.ok || readFailure(response.status, response.headers.get("X-Atk-Read-Failure")) !== "temporary") {
            readFailures.delete(key);
            return response;
          }
          failure = {response};
        } catch (error) {
          read.controller.signal.throwIfAborted();
          failure = {error};
        }
        const now = Date.now();
        const latest = readFailures.get(key);
        const count = Math.min(6, (latest?.count ?? 0) + 1);
        const since = latest?.since ?? now;
        const noticeAt = since + NOTICE_DELAY_MS;
        const next = now + recoveryDelay(count);
        if (readFailures.size >= 256 && !latest) readFailures.delete(readFailures.keys().next().value);
        readFailures.set(key, {screen, count, since, next: now < noticeAt ? Math.min(next, noticeAt) : next});
        // ユーザーの操作への応答（`prompt`）は、短いやり直しだけで失敗を知らせる。 pyfltr: allow-comment(判断の理由)
        if (read.hurried || attempt > 1 && (prompt || (!document.hidden && now >= noticeAt))) break;
        void failure.response?.text().catch(() => {});
      }
      if (failure.response) return failure.response;
      throw failure.error;
    };
    read.finished = perform().then(response => deliver(null, response), error => deliver(error));
  }
  return new Promise((resolve, reject) => {
    const abort = () => {
      read.clients.delete(settle);
      if (!read.clients.size) {
        if (reads.get(key) === read) {
          reads.delete(key);
          readFailures.delete(key);
        }
        read.controller.abort();
      }
      reject(signal.reason);
    };
    const settle = (error, response) => {
      signal?.removeEventListener("abort", abort);
      if (error) reject(error);
      else resolve(response);
    };
    read.clients.add(settle);
    signal?.addEventListener("abort", abort, {once: true});
  });
}

const QUIET_FAILURE_MS = 30 * 60_000;

export function recentlyObserved(at) {
  return Number.isFinite(at) && Date.now() - at < QUIET_FAILURE_MS;
}

export function createReadRecovery(signal, attempt) {
  let timer;
  let pending = null;
  let failures = 0;
  const stopTimer = () => clearTimeout(timer);
  signal.addEventListener("abort", stopTimer, {once: true});
  async function perform() {
    stopTimer();
    try {
      if (!await attempt(failures) || signal.aborted) return;
      failures += 1;
      timer = setTimeout(run, recoveryDelay(failures));
    } finally {
      pending = null;
    }
  }
  function run() {
    return signal.aborted ? Promise.resolve() : pending ??= perform();
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible" || !failures) return;
    failures = 0;
    void run();
  }, {signal});
  return run;
}
