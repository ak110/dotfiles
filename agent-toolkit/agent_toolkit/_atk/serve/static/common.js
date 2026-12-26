import {focusScreenContent} from "./shell.js";
import {writeRequest} from "./write_request.js";

const bootstrap = readBootstrap();

export const BASE_PATH = typeof bootstrap.base_path === "string" ? bootstrap.base_path : "";
export const INITIAL_HOSTS = bootstrap.remote_hosts ?? [];
export const SERVE_HOST = bootstrap.host_name || location.hostname;
export const WI_ROOT = bootstrap.wi_root || "WI保存元";
export const ENCRYPTED_TRANSPORT = bootstrap.encrypted_transport === true;

export function isTransportWorker(worker) {
  return Boolean(worker) && new URL(worker.scriptURL).pathname === `${BASE_PATH}/__transport/sw.js`;
}

// 読み直す前に始めた更新通知の購読は、Service Workerの側に約5秒残り、同時接続の上限（6本）を埋めて次の画面の取
// 得を止める。
// このため、読み直す画面では購読を始めない。 pyfltr: allow-comment(外部制約)
export const LEAVING_TRANSPORT = !ENCRYPTED_TRANSPORT && isTransportWorker(globalThis.navigator?.serviceWorker?.controller);
if (LEAVING_TRANSPORT) {
  void navigator.serviceWorker.getRegistration()
    .then(registration => registration?.unregister())
    .then(() => location.reload());
}

export const ATTACHMENT_LIMITS = bootstrap.attachment_limits;
export const SIGNED_IN_PASSKEY = bootstrap.signed_in ?? "";

export function interruptedByShutdown(payload) {
  return payload?.code === "shutdown";
}

let assetsChanged = false;
const originals = new Map();
const controlValue = control => ["checkbox", "radio"].includes(control.type) ? control.checked : control.value;
function isDraft(control) {
  if (!control.isConnected) return false;
  if (control.closest("dialog") && control.dataset.initialValue === undefined && !control.checkVisibility()) return false;
  if (control.type === "search" || control.closest("[data-view-only]")) return false;
  if (originals.get(control) === null) return true;
  return controlValue(control) !== (control.dataset.initialValue ?? originals.get(control));
}
document.addEventListener("focusin", ({target}) => {
  if (target.matches("input, select, textarea") && !(originals.has(target) && isDraft(target))) {
    originals.set(target, controlValue(target));
  }
  syncUnloadWarning();
}, true);
document.addEventListener("input", ({target}) => {
  if (!originals.has(target)) originals.set(target, undefined);
  syncUnloadWarning();
}, true);
document.addEventListener("close", ({target}) => {
  for (const control of originals.keys()) if (target.contains(control)) originals.delete(control);
  syncUnloadWarning();
}, true);
export function markEdited(control) {
  originals.set(control, null);
  syncUnloadWarning();
}
export function markRestored(control) {
  originals.set(control, control.type === "checkbox" ? control.defaultChecked : control.dataset.initialValue ?? null);
  markDraftKept(control, true);
}
export function markDraftKept(control, kept) {
  if (kept) control.dataset.draftKept = "";
  else delete control.dataset.draftKept;
  syncUnloadWarning();
}
export function markUnedited(control) {
  control.dataset.initialValue = control.value;
  originals.delete(control);
  syncUnloadWarning();
}
function hasDraft() {
  return [...originals.keys()].some(isDraft);
}
function reloadForNewAssets() {
  if (assetsChanged && !hasDraft()) location.reload();
}
// 常に登録するとbfcacheが使われないため、残せない書きかけがある間だけ登録する。 pyfltr: allow-comment(外部制約)
function losesDraft() {
  return [...originals.keys()].some(control => isDraft(control) && control.dataset.draftKept === undefined);
}
function warnOnUnload(event) {
  if (losesDraft()) event.preventDefault();
}
function syncUnloadWarning() {
  if (losesDraft()) globalThis.addEventListener?.("beforeunload", warnOnUnload);
  else globalThis.removeEventListener?.("beforeunload", warnOnUnload);
}
const nativeFetch = globalThis.fetch;
globalThis.fetch = async (...args) => {
  const response = await nativeFetch(...args).catch(error => {
    if (error.name === "AbortError") throw error;
    throw new Error(`${SERVE_HOST}から応答がありませんでした。`, {cause: error});
  });
  if (response.headers.get("X-Atk-Login") && !hasDraft()) location.reload();
  const served = response.headers.get("X-Atk-Assets");
  if (bootstrap.assets && served && served !== bootstrap.assets) {
    assetsChanged = true;
    reloadForNewAssets();
  }
  return response;
};
for (const kind of ["json", "text"]) {
  const read = Response.prototype[kind];
  Response.prototype[kind] = async function () {
    return read.call(this).catch(error => {
      if (error.name === "AbortError") throw error;
      throw new Error(`${SERVE_HOST}からの応答を読み取れませんでした。通信が途中で切れたか、ログインなど別の画面が返っています。`, {cause: error});
    });
  };
}
document.addEventListener("visibilitychange", reloadForNewAssets);

const repositoryOrderKey = `atk:${BASE_PATH}:repository-order`;

export function orderedRepositories(items, key = item => item) {
  let order;
  try {
    order = JSON.parse(localStorage.getItem(repositoryOrderKey));
  } catch {
    return items;
  }
  if (!Array.isArray(order)) return items;
  const positions = new Map(order.map((repo, index) => [repo, index]));
  const rank = item => positions.get(key(item)) ?? order.length;
  return [...items].sort((a, b) => rank(a) - rank(b));
}

export function saveRepositoryOrder(order) {
  localStorage.setItem(repositoryOrderKey, JSON.stringify(order));
  document.dispatchEvent(new Event("atk-repository-order"));
}

export function repositoryShortName(repo, shortName = "") {
  return shortName || (typeof repo === "string" ? repo.split("/").at(-1) : "") || "";
}

// 値は`atk config show`と同じ表記（true/false、auto、配列はJSON）で示し、和訳しない。 pyfltr: allow-comment(判断の理由)
export function valueLabel(key, item, value) {
  if (value == null || value === "") return "未指定";
  return String(value);
}

const USD_FORMAT = new Intl.NumberFormat("ja-JP", {
  style: "currency", currency: "USD", currencyDisplay: "code", minimumFractionDigits: 2, maximumFractionDigits: 4,
});

export function formatUsd(value, {whole = false} = {}) {
  if (!Number.isFinite(value)) return "—";
  if (whole) return `USD ${Math.round(value)}`;
  if (value > 0 && value < 0.0001) return "USD 0.0001未満";
  return USD_FORMAT.format(value);
}

export function formatCliTime(value) {
  const date = value instanceof Date ? value : new Date(value);
  if (value === null || value === undefined || value === "" || Number.isNaN(date.getTime())) return String(value ?? "");
  const pad = number => String(number).padStart(2, "0");
  const offset = -date.getTimezoneOffset();
  const zone = `${offset < 0 ? "-" : "+"}${pad(Math.floor(Math.abs(offset) / 60))}:${pad(Math.abs(offset) % 60)}`;
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}${zone}`;
}

export function formatDisplayTime(value, {weekday = false, seconds = false, unknown = "不明"} = {}) {
  if (value === null || value === undefined || value === "") return unknown;
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return unknown;
  const part = Object.fromEntries(new Intl.DateTimeFormat("en-CA", {
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
    second: seconds ? "2-digit" : undefined, hourCycle: "h23",
  }).formatToParts(date).map(item => [item.type, item.value]));
  const day = weekday ? `(${new Intl.DateTimeFormat("ja-JP", {weekday: "short"}).format(date)})` : "";
  return `${part.year}-${part.month}-${part.day}${day} ${part.hour}:${part.minute}${seconds ? `:${part.second}` : ""}`;
}

export function identifierElement(text, tag = "span") {
  const element = document.createElement(tag);
  element.className = "identifier";
  element.textContent = text;
  return element;
}

const IDENTIFIER_RUN = /([（「『【〔［｛〈《]*)((?![:;,.!?)\]}])[\x21-\x7e](?:[\x20-\x7e]*[\x21-\x7e])?)([）」』】〕］｝〉》、。，．：；！？]*)/g;

export function textWithIdentifiers(text) {
  const source = String(text ?? "");
  const nodes = [];
  let last = 0;
  for (const match of source.matchAll(IDENTIFIER_RUN)) {
    const [whole, opening, identifier, closing] = match;
    if (!/[0-9A-Za-z]/.test(identifier)) continue;
    if (match.index > last) nodes.push(source.slice(last, match.index));
    if (opening || closing) {
      const unit = document.createElement("span");
      unit.className = "identifier-unit";
      unit.append(opening, identifierElement(identifier), closing);
      nodes.push(unit);
    } else nodes.push(identifierElement(identifier));
    last = match.index + whole.length;
  }
  if (last < source.length) nodes.push(source.slice(last));
  return nodes;
}

export function diagnostic(screen, host, target, reason) {
  return `［${screen} / ${host} / ${target}］${reason}`;
}

function readBootstrap() {
  const element = document.getElementById("serve-bootstrap");
  return element ? JSON.parse(element.textContent) : {};
}

const updateErrors = new Map();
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

const updateRetriesInProgress = new Set();

function updateAdvice(keys) {
  if (keys.includes("place")) return "";
  const host = keys.every(key => key.startsWith("host:")) && keys[0]?.slice("host:".length);
  const next = host ? `${host}の電源とSSHの接続を確かめてください。` :
    keys.every(key => key === "sync") ? "「再取得」を押して、表示される原因を確かめてください。" :
    `${SERVE_HOST}で「atk serve」が動いているか確かめてください。`;
  return `表示は最新でないことがあります。自動でやり直しています。続く時は、${next}`;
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
  if (updateRetriesInProgress.has(screen)) return;
  updateRetriesInProgress.add(screen);
  renderUpdateStatus();
  try {
    await retrieve();
  } finally {
    updateRetriesInProgress.delete(screen);
    renderUpdateStatus();
  }
}

// 端末は、画面が隠れている間に通信を止め、表へ戻してから数秒は通信できないことがある。
// 隠れている間と戻した直後の失敗は、自動のやり直しで直るまで待ってから知らせる。 pyfltr: allow-comment(外部制約)
const RESUME_SETTLE_MS = 15_000;
let settlingUntil = 0;
let settlingTimer;

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  clearTimeout(settlingTimer);
  settlingUntil = Date.now() + RESUME_SETTLE_MS;
  settlingTimer = setTimeout(() => {
    settlingUntil = 0;
    renderUpdateStatus();
  }, RESUME_SETTLE_MS);
  renderUpdateStatus();
  for (const history of readFailures.values()) {
    history.count = 0;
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
  const settling = Date.now() < settlingUntil;
  const retrying = !settling && updateRetriesInProgress.has(screen);
  const failures = settling ? [] : [...(updateErrors.get(screen)?.values() ?? [])];
  const button = updateStatus.querySelector("button");
  const panel = document.getElementById(`screen-${screen}`);
  const dialog = [...document.querySelectorAll("dialog[open]")].at(-1);
  const anchor = panel?.querySelector(".app-header");
  const retryFocused = document.activeElement === button;
  if (dialog && updateStatus.parentElement !== dialog) dialog.prepend(updateStatus);
  if (!dialog && anchor && anchor.nextElementSibling !== updateStatus) anchor.after(updateStatus);
  setBusy(button, retrying);
  // 帯が出ている間だけ隠れる操作（利用枠の再取得）へも戻せるよう、先に帯を消す。 pyfltr: allow-comment(判断の理由)
  updateStatus.hidden = failures.length === 0 && !retrying;
  if (!failures.length && !retrying && retryFocused) {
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
  updateStatus.querySelector("[data-update-retrying]").textContent = retrying ? "再取得しています。" : "";
  if (status.textContent !== message) status.textContent = message;
  const advice = updateStatus.querySelector("[data-update-advice]");
  if (advice) advice.textContent = !failures.length ? "" : updateAdvice([...updateErrors.get(screen).keys()]);
  button.onclick = () => {
    if (retrying) return;
    rememberRetryFocus();
    for (const history of readFailures.values()) {
      if (history.screen === screen) retryReadNow(history);
    }
    new Set(failures.map(item => item.retry)).forEach(retry => retry());
  };
}

if (updateStatus) {
  const observer = new MutationObserver(renderUpdateStatus);
  for (const dialog of document.querySelectorAll("dialog")) observer.observe(dialog, {attributes: true, attributeFilter: ["open"]});
}

export function recoveryDelay(failures) {
  return Math.min(30_000, 1500 * 2 ** Math.min(5, failures - 1));
}

const displayedRetries = new Map();

export function stopDisplayedRetry(screen, key) {
  const id = JSON.stringify([screen, key]);
  clearTimeout(displayedRetries.get(id)?.timer);
  displayedRetries.delete(id);
}

export function retryDisplayedRead(screen, key, retry, manual = retry) {
  const id = JSON.stringify([screen, key]);
  const count = (displayedRetries.get(id)?.count ?? 0) + 1;
  stopDisplayedRetry(screen, key);
  async function run(retrieve = retry) {
    if (displayedRetries.get(id) !== entry || entry.pending) return;
    clearTimeout(entry.timer);
    entry.pending = true;
    try {
      await retrieve();
    } finally {
      if (displayedRetries.get(id) === entry) {
        entry.pending = false;
        entry.timer = setTimeout(run, delay);
      }
    }
  }
  const delay = recoveryDelay(count);
  const entry = {count, pending: false, run: () => run(), timer: setTimeout(run, delay)};
  displayedRetries.set(id, entry);
  return () => run(manual);
}

export function setDisplayedReadError(screen, key, message, retry, manual = retry) {
  setUpdateError(screen, key, message, retryDisplayedRead(screen, key, retry, manual));
}

export function setUpdateError(screen, key, message, retry) {
  if (!updateErrors.has(screen)) updateErrors.set(screen, new Map());
  const errors = updateErrors.get(screen);
  if (message) {
    errors.set(key, {message, retry, located: key === "place" || key.startsWith("host:")});
  } else {
    stopDisplayedRetry(screen, key);
    errors.delete(key);
  }
  renderUpdateStatus();
}

export function recordUpdateSuccess(screen, key) {
  setUpdateError(screen, key);
}

document.addEventListener("atk-screen-change", renderUpdateStatus);

const reads = new Map();
const readFailures = new Map();

function retryReadNow(history) {
  history.next = Date.now();
  history.wake?.();
}

export const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

export function recoverRead(screen, url, options = {}, timeoutMs = 45_000) {
  const {signal, fresh, ...requestOptions} = options;
  if (signal?.aborted) return Promise.reject(signal.reason);
  const headers = new Headers(options.headers);
  headers.delete("X-Atk-Request-Id");
  const key = JSON.stringify([screen, url, options.method ?? "GET", options.body, [...headers], timeoutMs]);
  let read = reads.get(key);
  if (read && fresh) {
    return read.finished.then(() => recoverRead(screen, url, {...requestOptions, signal}, timeoutMs));
  }
  if (!read) {
    read = {clients: new Set(), controller: new AbortController()};
    reads.set(key, read);
    const deliver = (error, response) => {
      if (reads.get(key) === read) reads.delete(key);
      const waiting = [...read.clients];
      const responses = response && waiting.map((_, index) => index ? response.clone() : response);
      waiting.forEach((client, index) => client(error, responses?.[index]));
    };
    const perform = async () => {
      let failure;
      for (let attempt = 0; attempt < 2; attempt++) {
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
          const timeout = AbortSignal.timeout(timeoutMs);
          const response = await fetch(url, {...requestOptions, signal: AbortSignal.any([timeout, read.controller.signal])});
          if (response.ok || readFailure(response.status, response.headers.get("X-Atk-Read-Failure")) !== "temporary") {
            readFailures.delete(key);
            return response;
          }
          failure = {response};
          if (!attempt) void response.text().catch(() => {});
        } catch (error) {
          read.controller.signal.throwIfAborted();
          failure = {error};
        }
        const count = Math.min(6, (history?.count ?? 0) + 1);
        if (readFailures.size >= 256 && !readFailures.has(key)) readFailures.delete(readFailures.keys().next().value);
        readFailures.set(key, {screen, count, next: Date.now() + recoveryDelay(count)});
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
        if (reads.get(key) === read) reads.delete(key);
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
  let pending = false;
  let failures = 0;
  const stopTimer = () => clearTimeout(timer);
  signal.addEventListener("abort", stopTimer, {once: true});
  async function run() {
    if (pending || signal.aborted) return;
    stopTimer();
    pending = true;
    try {
      if (!await attempt(failures) || signal.aborted) return;
      failures += 1;
      timer = setTimeout(run, recoveryDelay(failures));
    } finally {
      pending = false;
    }
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible" || !failures) return;
    failures = 0;
    void run();
  }, {signal});
  return run;
}

const DEFAULT_STALL_MS = 45000;

function stallMs() {
  const value = bootstrap.stall_ms;
  return Number.isFinite(value) && value > 0 ? value : DEFAULT_STALL_MS;
}

// コメント行のハートビートは`EventSource`がスクリプトへ渡さないため、接続が途中で止まっても検知できない。
// `beforeunload`はbfcacheを無効にするため使わない。 pyfltr: allow-comment(外部制約)
export function connectEvents(path, handlers) {
  const url = BASE_PATH + path;
  const limit = stallMs();
  const eventNames = new Set(["heartbeat", "open", "error", "subscribed", ...Object.keys(handlers)]);
  let source = null;
  let lastSeen = 0;
  let timer = null;
  let retryTimer;
  let failures = 0;
  let subscribed = false;
  let shared = null;
  const touch = () => { lastSeen = Date.now(); };
  const broadcast = (name, data = "") => shared?.channel.postMessage([name, data]);

  const screen = {"/api/events": "wi", "/api/plans/events": "plans", "/api/sessions/events": "sessions"}[path];

  function reconnect() {
    if (!source && shared) {
      broadcast("retry");
      return;
    }
    clearTimeout(retryTimer);
    retryTimer = undefined;
    source?.close();
    open();
  }

  function restart() {
    failures = 0;
    reconnect();
  }

  function resume() {
    if (document.visibilityState !== "visible") return;
    if (failures > 0 || source && Date.now() - lastSeen > limit) restart();
  }

  function showDisconnect() {
    subscribed = false;
    failures += 1;
    // `EventSource`は応答の状態コードを渡さないため、ログイン切れで閉じられたかを別の取得で確かめる。
    // pyfltr: allow-comment(外部制約)
    void fetch(BASE_PATH + "/static/common.js", {method: "HEAD", cache: "no-store"}).catch(() => {});
    if (screen && failures >= 2) setUpdateError(screen, "sse", "更新情報を取得できません。", restart);
  }

  function disconnected() {
    if (retryTimer !== undefined) return;
    deliver("error", new Event("error"));
    broadcast("error");
    source?.close();
    retryTimer = setTimeout(reconnect, recoveryDelay(failures));
  }

  function deliver(name, event) {
    if (name === "error") showDisconnect();
    else touch();
    if (name === "open") {
      failures = 0;
      subscribed = false;
      if (screen) recordUpdateSuccess(screen, "sse");
    }
    if (name === "subscribed") subscribed = true;
    if (Object.hasOwn(handlers, name)) handlers[name](event);
  }

  function open() {
    source = new EventSource(url);
    touch();
    source.addEventListener("error", disconnected);
    for (const name of eventNames) {
      if (name === "error") continue;
      source.addEventListener(name, (event) => {
        deliver(name, event);
        broadcast(name, event.data ?? "");
      });
    }
  }

  function check() {
    if (!source) return;
    if (source.readyState === EventSource.CLOSED || Date.now() - lastSeen > limit) {
      disconnected();
    }
  }

  function close() {
    clearTimeout(retryTimer);
    retryTimer = undefined;
    failures = 0;
    subscribed = false;
    if (screen) setUpdateError(screen, "sse");
    clearInterval(timer);
    timer = null;
    if (source) source.close();
    source = null;
    shared?.dispose();
    shared = null;
  }

  function startSource() {
    open();
    timer = setInterval(check, Math.max(100, Math.min(5000, limit / 3)));
  }

  function receive({data: packet}) {
    if (!Array.isArray(packet) || packet.length !== 2 || typeof packet[1] !== "string") return;
    const [name, data] = packet;
    if (name === "unsupported" && !source && shared) {
      close();
      startSource();
    }
    else if (name === "probe" && source && subscribed) broadcast("available");
    else if (name === "retry" && source) restart();
    else if (!source && name === "available" && !subscribed) deliver("subscribed", new MessageEvent("subscribed"));
    else if (!source && eventNames.has(name)) deliver(name, new MessageEvent(name, {data}));
  }

  function start() {
    if (source || shared || LEAVING_TRANSPORT) return;
    const locks = globalThis.navigator?.locks;
    if (!globalThis.isSecureContext || !locks || typeof BroadcastChannel !== "function") {
      if (!startWorker()) startSource();
      return;
    }
    const name = `atk serve SSE: ${url}`;
    const controller = new AbortController();
    const {signal} = controller;
    const channel = new BroadcastChannel(name);
    shared = {channel, dispose: () => {
      controller.abort();
      channel.close();
    }};
    channel.addEventListener("message", receive);
    broadcast("probe");
    void locks.request(name, {signal}, async () => {
      if (signal.aborted) return;
      const {promise, resolve} = Promise.withResolvers();
      signal.addEventListener("abort", resolve, {once: true});
      startSource();
      await promise;
    }).catch(() => {
      if (signal.aborted) return;
      close();
      startSource();
    });
  }

  function startWorker() {
    if (typeof SharedWorker !== "function") return false;
    try {
      const worker = new SharedWorker(BASE_PATH + "/static/events_worker.js");
      const channel = worker.port;
      shared = {channel, dispose: () => {
        channel.postMessage(["close"]);
        channel.close();
      }};
      worker.addEventListener("error", () => {
        if (shared?.channel !== channel) return;
        close();
        startSource();
      }, {once: true});
      channel.addEventListener("message", receive);
      channel.start();
      channel.postMessage(["subscribe", path, limit, ENCRYPTED_TRANSPORT]);
      return true;
    } catch {
      return false;
    }
  }

  start();
  document.addEventListener("visibilitychange", resume);
  globalThis.addEventListener?.("pagehide", close);
  globalThis.addEventListener?.("pageshow", (event) => { if (event.persisted) start(); });
  return {close, reopen: start};
}

export function handleSseMessage(event, handlers, fallback = null) {
  let payload = null;
  try {
    payload = JSON.parse(event.data);
  } catch (_) {
    payload = null;
  }
  const handler = payload ? handlers[payload.type] : undefined;
  if (handler) return handler(payload);
  return fallback ? fallback(payload) : undefined;
}

export function isSelected(selection, candidate) {
  return Boolean(selection) && Object.keys(selection).every((key) => selection[key] === candidate[key]);
}


export function renderList(container, items, keyOf, render) {
  const existing = new Map();
  for (const node of container.children) {
    if (node.dataset.key) existing.set(node.dataset.key, node);
  }
  let cursor = container.firstChild;
  for (const item of items) {
    const key = keyOf(item);
    const reused = existing.get(key) ?? null;
    existing.delete(key);
    const node = render(item, reused);
    node.dataset.key = key;
    if (reused && reused !== node) {
      if (reused === cursor) cursor = reused.nextSibling;
      reused.remove();
    }
    if (node === cursor) cursor = node.nextSibling;
    else container.insertBefore(node, cursor);
  }
  for (const node of existing.values()) node.remove();
}

export function renderWarnings(element, lines) {
  element.replaceChildren(...lines.map((line) => {
    const row = document.createElement("div");
    row.textContent = line;
    return row;
  }));
  element.hidden = lines.length === 0;
}

// タブの表示とウィンドウのフォーカスは別々に変わる（PWAのウィンドウはフォーカスだけが変わる）。
// pyfltr: allow-comment(外部制約)
export function resyncWhenVisible(resync, {focus = true} = {}) {
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") void resync();
  });
  if (focus) globalThis.addEventListener?.("focus", () => { void resync(); });
}

const TIMING_FLUSH_MS = 5000;
const TIMING_BUFFER_LIMIT = 50;
const pendingTimings = [];
let timingTimer = null;

export function newRequestId() {
  const random = globalThis.crypto?.randomUUID?.() ?? `${Date.now().toString(36)}${Math.random().toString(36).slice(2)}`;
  return random.replace(/-/g, "").slice(0, 16);
}

function flushTimings({beacon = false} = {}) {
  if (timingTimer !== null) {
    clearTimeout(timingTimer);
    timingTimer = null;
  }
  if (pendingTimings.length === 0) return;
  const body = JSON.stringify({records: pendingTimings.splice(0, pendingTimings.length)});
  const url = BASE_PATH + "/api/timings";
  // Chromiumは、Service Workerが通信を中継する画面が閉じると、送り始めた要求を中継の前に捨てることがある。
  // `sendBeacon`がtrueを返した後でも捨てる。
  // pyfltr: allow-comment(外部制約)
  const worker = globalThis.navigator?.serviceWorker?.controller;
  if (isTransportWorker(worker)) {
    worker.postMessage({type: "atk-send-timings", url, body});
    return;
  }
  if ((beacon || typeof fetch !== "function") && navigator.sendBeacon?.(url, new Blob([body], {type: "application/json"}))) return;
  if (typeof fetch === "function") {
    void fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body, keepalive: true}).catch(() => {});
  }
}

export function recordTiming(record) {
  pendingTimings.push(record);
  if (pendingTimings.length >= TIMING_BUFFER_LIMIT) flushTimings();
  else if (timingTimer === null) timingTimer = setTimeout(() => flushTimings(), TIMING_FLUSH_MS);
}

globalThis.addEventListener?.("pagehide", () => flushTimings({beacon: true}));

// ブラウザーは隠れたタブの描画を止めるため、描く前に隠れた時は待たず、処理を終えた時刻で記録する。
// pyfltr: allow-comment(外部制約)
function afterRender(done) {
  const processedAt = performance.now();
  let settled = false;
  const settle = (endedAt, rendered) => {
    if (settled) return;
    settled = true;
    document.removeEventListener("visibilitychange", settleWhenHidden);
    done(endedAt, rendered);
  };
  const settleWhenHidden = () => {
    if (document.hidden) settle(processedAt, false);
  };
  document.addEventListener("visibilitychange", settleWhenHidden);
  settleWhenHidden();
  if (!settled) setTimeout(() => requestAnimationFrame(() => settle(performance.now(), true)), 0);
}

export function beginOperation(screen, operation, {startedAt, ...fields} = {}) {
  const operationId = newRequestId();
  const now = performance.now();
  const started = Number.isFinite(startedAt) ? startedAt : now;
  let ended = false;
  return {
    timing: {operation_id: operationId, ...(fields.trigger ? {trigger: fields.trigger} : {})},
    end(outcome = "ok") {
      if (ended) return;
      ended = true;
      afterRender((endedAt) => recordTiming({
        screen, operation, kind: "operation", operation_id: operationId, outcome, ...fields,
        ...(now > started ? {queued_ms: now - started} : {}), total_ms: endedAt - started,
      }));
    },
  };
}

export async function timedFetch(screen, url, {timeoutMs, ...options} = {}, timing = {}) {
  const requestId = newRequestId();
  const headers = {...(options.headers || {}), "X-Atk-Request-Id": requestId};
  const started = performance.now();
  const path = String(url).replace(BASE_PATH, "").split("?")[0];
  const base = {
    screen,
    operation: timing.operation || `${options.method || "GET"} ${path}`,
    route: path,
    request_id: requestId,
    ...(timing.trigger ? {trigger: timing.trigger} : {}),
    ...(timing.operation_id ? {operation_id: timing.operation_id} : {}),
    ...(Number.isFinite(timing.notify_delay_ms) ? {notify_delay_ms: timing.notify_delay_ms} : {}),
  };
  let response;
  try {
    const read = !options.method || options.method === "GET" || path === "/api/sessions/search";
    response = await (read ? recoverRead(screen, url, {...options, headers}) : writeRequest(url, {timeoutMs, ...options, headers}));
  } catch (error) {
    const outcome = error?.name === "AbortError" ? "aborted" : "network-error";
    recordTiming({...base, outcome, total_ms: performance.now() - started});
    throw error;
  }
  let recorded = false;
  const finish = (bodyAt) => {
    if (recorded) return;
    recorded = true;
    afterRender((endedAt, rendered) => recordTiming({
      ...base, status: response.status, fetch_ms: bodyAt - started, ...(rendered ? {render_ms: endedAt - bodyAt} : {}),
      total_ms: endedAt - started,
    }));
  };
  let wrapped = false;
  for (const method of ["json", "text", "blob"]) {
    if (typeof response[method] !== "function") continue;
    const original = response[method].bind(response);
    try {
      response[method] = async () => {
        try {
          return await original();
        } finally {
          finish(performance.now());
        }
      };
      wrapped = true;
    } catch (_) {
    }
  }
  if (!wrapped) finish(performance.now());
  return response;
}

export function notifyDelayMs(event) {
  try {
    const published = JSON.parse(event?.data ?? "{}").published_at_ms;
    return Number.isFinite(published) ? Date.now() - published : undefined;
  } catch (_) {
    return undefined;
  }
}

export function orderedHosts(remote, local = "") {
  const hosts = Array.isArray(remote) ? remote.filter(name => typeof name === "string" && name) : [];
  return [...new Set([local, ...hosts])];
}

export function loadingState(label) {
  const mark = document.createElement("span");
  mark.className = "loading-state";
  mark.setAttribute("role", "progressbar");
  mark.setAttribute("aria-label", label);
  return mark;
}

// 処理中の操作。disabledにするとフォーカスが外れるため、aria-disabledで受け付けを止める。
// 処理中の印（回転）はapp.cssの`button[aria-busy="true"]`が、ボタンの外寸を保ったまま出す。
// pyfltr: allow-comment(判断の理由)
export function setBusy(button, busy) {
  if (busy) {
    button.setAttribute("aria-busy", "true");
    button.setAttribute("aria-disabled", "true");
  } else {
    button.removeAttribute("aria-busy");
    button.removeAttribute("aria-disabled");
  }
}

export function attachScrollEdges(scroller, toolbar, observed, options = {}) {
  const group = document.createElement("span");
  group.className = "ui-actions";
  const move = (label, bottom) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "button-secondary";
    if (options.icons) {
      button.classList.add("browse-icon-action");
      button.setAttribute("aria-label", label);
      button.dataset.tooltip = label;
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      const use = document.createElementNS(svg.namespaceURI, "use");
      svg.classList.add("app-icon");
      svg.setAttribute("aria-hidden", "true");
      use.setAttribute("href", bottom ? "#icon-chevrons-down" : "#icon-chevrons-up");
      svg.append(use);
      button.append(svg);
    } else button.textContent = label;
    button.addEventListener("click", () => {
      if (button.getAttribute("aria-disabled") === "true") return;
      if (bottom) options.beforeEnd?.();
      scroller.scrollTop = bottom ? scroller.scrollHeight : 0;
    });
    group.append(button);
  };
  move("先頭へ", false);
  move("末尾へ", true);
  toolbar.append(group);
  const update = () => {
    const disabled = !scroller.clientHeight || !(options.hasMore?.() || scroller.scrollHeight > scroller.clientHeight + 1);
    for (const button of group.children) button.setAttribute("aria-disabled", String(disabled));
  };
  const resize = new ResizeObserver(update);
  resize.observe(scroller);
  resize.observe(observed);
  const mutation = new MutationObserver(update);
  mutation.observe(observed, {childList: true, subtree: true, characterData: true});
  update();
  return update;
}

export function bindSearchScopeTooltip(search) {
  const field = search.closest(".browse-search-field");
  const tooltip = field.querySelector('[role="tooltip"]');
  const allowTooltip = () => field.removeAttribute("data-dismissed");
  field.addEventListener("pointerenter", allowTooltip);
  search.addEventListener("focus", allowTooltip);
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || !tooltip.getClientRects().length) return;
    field.setAttribute("data-dismissed", "");
  });
}
