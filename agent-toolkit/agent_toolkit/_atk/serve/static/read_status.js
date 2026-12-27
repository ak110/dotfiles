import {NOTICE_DELAY_MS, SERVE_HOST, setBusy} from "./common.js";
import {sendWhenConnected} from "./connection_recovery.js";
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

const updateRetriesInProgress = new Map();

export function hostCheck(host) {
  return `${host}の電源とSSHの接続を確かめてください。`;
}

function updateAdvice(screen, noticed) {
  // 種類だけの失敗はサーバーが知らせるため、ほかの失敗があれば、そちらの確かめ方を示す。 pyfltr: allow-comment(判断の理由)
  const outside = new Map([...noticed].filter(([key, item]) => key !== "sse" || !item.check));
  const errors = outside.size ? outside : noticed;
  const keys = [...errors.keys()];
  if (keys.includes("place")) return errors.get("place").check ?? "";
  const host = keys.every(key => key.startsWith("host:")) && keys[0]?.slice("host:".length);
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

export async function runUpdateRetry(screen, retrieve) {
  updateRetriesInProgress.set(screen, (updateRetriesInProgress.get(screen) ?? 0) + 1);
  renderUpdateStatus();
  try {
    await retrieve();
  } finally {
    const remaining = updateRetriesInProgress.get(screen) - 1;
    if (remaining) updateRetriesInProgress.set(screen, remaining);
    else updateRetriesInProgress.delete(screen);
    renderUpdateStatus();
  }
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
    entry.count = 0;
    void entry.run();
  }
});

function renderUpdateStatus() {
  if (!updateStatus) return;
  const screen = document.body.dataset.screen;
  const retrying = updateRetriesInProgress.has(screen);
  const now = Date.now();
  const errors = [...(updateErrors.get(screen) ?? [])];
  const noticed = new Map(errors.filter(([, item]) => item.noticeAt <= now));
  const failures = [...noticed.values()];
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
    restartReads(screen);
    const retries = new Map([...noticed].map(([key, item]) => [item.retry, key]));
    void runUpdateRetry(screen, () => Promise.allSettled([...retries].map(([retry, key]) => retryUntilAnswered(screen, key, retry))));
  };
}

if (updateStatus) {
  const observer = new MutationObserver(renderUpdateStatus);
  for (const dialog of document.querySelectorAll("dialog")) observer.observe(dialog, {attributes: true, attributeFilter: ["open"]});
}

export function recoveryDelay(failures) {
  return Math.min(30_000, 1500 * 2 ** Math.min(5, failures - 1));
}

// 押した読み取りの間に届いた更新は、続けて別の読み直しを始める。その終わりまで待つと、失敗が分かった後も処理中が続く。
// pyfltr: allow-comment(判断の理由)
const awaitedAnswers = new Map();

async function retryUntilAnswered(screen, key, retry) {
  const {promise, resolve} = Promise.withResolvers();
  awaitedAnswers.set(JSON.stringify([screen, key]), resolve);
  await Promise.race([promise, retry()]);
}

function answerRetry(screen, key) {
  awaitedAnswers.get(JSON.stringify([screen, key]))?.();
}

const displayedRetries = new Map();

export function stopDisplayedRetry(screen, key) {
  const id = JSON.stringify([screen, key]);
  clearTimeout(displayedRetries.get(id)?.timer);
  displayedRetries.delete(id);
}

export function retryDisplayedRead(screen, key, retry, manual = retry, duringRetry) {
  const id = JSON.stringify([screen, key]);
  const count = (displayedRetries.get(id)?.count ?? 0) + 1;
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
  const delay = recoveryDelay(count);
  const entry = {count, pending: null, run: () => run(), timer: setTimeout(run, delay)};
  displayedRetries.set(id, entry);
  return () => entry.pending && duringRetry ? duringRetry() : run(manual);
}

export function setDisplayedReadError(screen, key, message, retry, {shown, manual = retry, duringRetry, check} = {}) {
  setUpdateError(screen, key, message, retryDisplayedRead(screen, key, retry, manual, duringRetry), {shown, check});
  answerRetry(screen, key);
}

export function setUpdateError(screen, key, message, retry, {shown, check, settle = false} = {}) {
  if (!updateErrors.has(screen)) updateErrors.set(screen, new Map());
  const errors = updateErrors.get(screen);
  if (message) {
    const noticeAt = settle ? errors.get(key)?.noticeAt ?? Date.now() + NOTICE_DELAY_MS : 0;
    errors.set(key, {message, retry, shown, check, noticeAt, located: key === "place" || key.startsWith("host:")});
  } else {
    stopDisplayedRetry(screen, key);
    errors.delete(key);
    answerRetry(screen, key);
  }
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

// 失敗が続いて延びた間隔のままでは、押した後の処理中の表示が長く残るため、試す回数と間隔を最初に戻す。
// pyfltr: allow-comment(判断の理由)
function restartReads(screen) {
  for (const read of reads.values()) if (read.screen === screen) read.attempt = 1;
  for (const history of readFailures.values()) if (history.screen === screen) history.count = 0;
  retryReadsNow(screen);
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

function hiddenScreenHeaders(screen) {
  return isHiddenRead(screen) ? {"X-Atk-Hidden-Screen": "1"} : {};
}

// HTTP/1.1では同じサイトへの接続が6本までで、更新通知が1本を使う。隠れた画面の遅い読み取りが残りを埋めると、
// 見えている画面の読み取りが空きを待つため、隠れた画面の分は1つずつ送る。 pyfltr: allow-comment(外部制約)
let hiddenReading = false;
let turnChanged = Promise.withResolvers();

function wakeHiddenReads() {
  turnChanged.resolve();
  turnChanged = Promise.withResolvers();
}

document.addEventListener("atk-screen-change", wakeHiddenReads);

// WIの参照は、どの画面でもその上のダイアログに出る。 pyfltr: allow-comment(判断の理由)
function isHiddenRead(screen) {
  if (screen === "wi" && document.querySelector(".wi-reference-layer dialog[open]")) return false;
  return screen !== document.body.dataset.screen;
}

async function takeReadTurn(screen, signal) {
  while (hiddenReading && isHiddenRead(screen)) {
    await turnChanged.promise;
    signal?.throwIfAborted();
  }
  if (!isHiddenRead(screen)) return () => {};
  hiddenReading = true;
  return () => {
    hiddenReading = false;
    wakeHiddenReads();
  };
}

async function sendRead(screen, url, {signal, headers, ...options} = {}, timeoutMs = 45_000) {
  const endTurn = await takeReadTurn(screen, signal);
  try {
    return await sendWhenConnected(async resumed => {
      const requestedAt = Date.now();
      const response = await fetch(url, {
        ...options, headers: {...headers, ...hiddenScreenHeaders(screen)},
        signal: AbortSignal.any([AbortSignal.timeout(timeoutMs), resumed, ...(signal ? [signal] : [])]),
      });
      await response.clone().arrayBuffer().catch(() => resumed.throwIfAborted());
      if (response.ok) keepResponse(url, response.clone(), requestedAt);
      return response;
    }, signal);
  } finally {
    endTurn();
  }
}

export function recoverRead(screen, url, options = {}, timeoutMs = 45_000) {
  const {signal, fresh, kept, prompt, ...requestOptions} = options;
  if (kept) return keptResponse(url);
  if (signal?.aborted) return Promise.reject(signal.reason);
  const headers = new Headers(options.headers);
  headers.delete("X-Atk-Request-Id");
  const key = JSON.stringify([screen, url, options.method ?? "GET", options.body, [...headers], timeoutMs]);
  let read = reads.get(key);
  if (read && prompt) hurryRead(key, read);
  if (read && fresh) {
    return read.finished.then(() => recoverRead(screen, url, {...requestOptions, prompt, signal}, timeoutMs));
  }
  if (!read) {
    read = {screen, clients: new Set(), controller: new AbortController()};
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
      for (read.attempt = 1; ; read.attempt += 1) {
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
          const response = await sendRead(screen, url, {...requestOptions, signal: read.controller.signal}, timeoutMs);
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
        if (read.hurried || read.attempt > 1 && (prompt || (!document.hidden && now >= noticeAt))) break;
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
