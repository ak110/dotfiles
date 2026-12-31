import {childItems, firstControl, holdFocus} from "./focus_keeper.js";
import {forgetKept} from "./kept_reads.js";
import {PAGE_ID, markShown, recoverRead} from "./read_status.js";
import {throughTransport} from "./transport_recovery.js";
import {writeRequest} from "./write_request.js";

export * from "./event_stream.js";
export * from "./read_status.js";

const bootstrap = readBootstrap();

export const BASE_PATH = typeof bootstrap.base_path === "string" ? bootstrap.base_path : "";
export const INITIAL_HOSTS = bootstrap.remote_hosts ?? [];
export const SERVE_HOST = bootstrap.host_name || location.hostname;
export const RESENDING = `${SERVE_HOST}から応答がないため、自動で送り直しています。二重に実行されることはありません。`;
export const PRESS_AGAIN = "もう一度押すと、結果を確かめられます。二重に実行されることはありません。";
export const WI_ROOT = bootstrap.wi_root || "WI保存元";
export const STALL_MS = bootstrap.stall_ms;
export const NOTICE_DELAY_MS = bootstrap.notice_delay_ms ?? 30_000;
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
// ブラウザーは、一部が見えている部品へTabキーで移っても画面を送らない。上端に留まる操作の帯の下にも隠さない。
// pyfltr: allow-comment(外部制約)
let tabbing = false;
document.addEventListener("keydown", ({key}) => { tabbing = key === "Tab"; }, true);
document.addEventListener("keyup", () => { tabbing = false; }, true);
document.addEventListener("focusin", ({target}) => {
  if (!tabbing || !target.matches("a[href], button, input, select, textarea, summary")) return;
  target.scrollIntoView({block: "nearest", inline: "nearest", behavior: "instant"});
  const pane = target.closest(".browse-detail");
  const toolbar = pane?.querySelector(".reading-toolbar");
  if (!toolbar || toolbar.contains(target) || !(toolbar.compareDocumentPosition(target) & Node.DOCUMENT_POSITION_FOLLOWING)) return;
  const covered = toolbar.getBoundingClientRect().bottom + parseFloat(getComputedStyle(pane).scrollPaddingTop) - target.getBoundingClientRect().top;
  if (covered > 0) pane.scrollTop -= covered;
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
// Service Workerの控えから開いた画面は、控えが新しくなる前に読み直しても同じ古い画面になる。
// pyfltr: allow-comment(判断の理由)
const keptPage = document.documentElement?.dataset?.kept !== undefined;
const SHELL_REQUEST_INTERVAL_MS = 60_000;
let shellRequestedAt = -Infinity;
function requestShell(worker) {
  if (performance.now() - shellRequestedAt < SHELL_REQUEST_INTERVAL_MS) return;
  shellRequestedAt = performance.now();
  worker.postMessage({type: "atk-shell-refresh"});
}
// 端末の一覧は、開いている画面が知らせを受けて読み直す。画面全体を読み直すと、開いた行が閉じる。 pyfltr: allow-comment(判断の理由)
function sameShell(latest) {
  return JSON.stringify({...latest, remote_hosts: null}) === JSON.stringify({...bootstrap, remote_hosts: null});
}
const serviceWorker = globalThis.isSecureContext && globalThis.navigator?.serviceWorker;
if (serviceWorker) {
  serviceWorker.addEventListener("message", ({data}) => {
    if (data?.type !== "atk-shell" || data.scope !== `${BASE_PATH}/`) return;
    shellRequestedAt = -Infinity;
    if (data.bootstrap ? sameShell(data.bootstrap) : !keptPage) return;
    assetsChanged = true;
    reloadForNewAssets();
  });
  // 控えから開いた画面でも頼む。画面ができる前に控えの更新が終わると、その知らせは届かない。 pyfltr: allow-comment(外部制約)
  void serviceWorker.ready.then(({active}) => { if (active) requestShell(active); });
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
  const response = await throughTransport(() => nativeFetch(...args)).catch(error => {
    if (error.name === "AbortError") throw error;
    throw new Error(`${SERVE_HOST}から応答がありませんでした。`, {cause: error});
  });
  if (response.headers.get("X-Atk-Login")) void forgetKept().then(() => { if (!hasDraft()) location.reload(); });
  const served = response.headers.get("X-Atk-Assets");
  if (bootstrap.assets && served && served !== bootstrap.assets) {
    if (keptPage && serviceWorker?.controller) requestShell(serviceWorker.controller);
    else {
      assetsChanged = true;
      reloadForNewAssets();
    }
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
export function valueLabel(value) {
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


export function renderList(container, items, keyOf, render, {whenEmpty = () => []} = {}) {
  const restoreFocus = holdFocus(container, {
    items: childItems(container), fallback: (row, near) => [firstControl(row), ...near(), whenEmpty()].flat(),
  });
  const existing = new Map([...container.children].map(node => [node.dataset.key, node]));
  placeNodes(container, items.map(item => {
    const key = keyOf(item);
    const node = render(item, existing.get(key) ?? null);
    node.dataset.key = key;
    return node;
  }));
  restoreFocus();
}

// 動かした要素は、選択中の文字と押している途中のクリックを失うため、残る要素はなるべく動かさない。
// pyfltr: allow-comment(外部制約)
export function placeNodes(container, nodes) {
  const placed = new Set(nodes);
  for (const node of [...container.children]) if (!placed.has(node)) node.remove();
  let cursor = container.firstElementChild;
  for (const node of nodes) {
    if (cursor?.nextElementSibling === node) cursor = node;
    if (node === cursor) cursor = node.nextElementSibling;
    else container.insertBefore(node, cursor);
  }
}

// 押している間に行がずれると、離しても開かない。その間の描き直しを、離した後まで待たせる。
// タッチのclickは、離した通知より後の別の処理で届く。 pyfltr: allow-comment(外部制約)
export function holdWhilePressed(container) {
  let pressed = false;
  let waiting = null;
  let timer = null;
  const release = () => {
    pressed = false;
    const render = waiting;
    waiting = null;
    render?.();
  };
  container.addEventListener("pointerdown", event => {
    clearTimeout(timer);
    pressed ||= event.button === 0;
  });
  container.addEventListener("click", () => {
    clearTimeout(timer);
    pressed = false;
    if (waiting) timer = setTimeout(release);
  }, true);
  for (const type of ["pointerup", "pointercancel", "blur"]) {
    window.addEventListener(type, () => {
      if (!pressed) return;
      clearTimeout(timer);
      timer = setTimeout(release, 100);
    });
  }
  return render => {
    if (pressed) waiting = render;
    return pressed;
  };
}

// 描き直しても内容が同じ要素は、元の要素を残す。 pyfltr: allow-comment(外部制約)
export function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

export function equalNodes(shown, nodes) {
  const left = [...shown];
  return nodes.map(node => {
    const index = left.findIndex(existing => existing.isEqualNode(node));
    return index < 0 ? node : left.splice(index, 1)[0];
  });
}

export function keepEqualNodes(container, nodes) {
  placeNodes(container, equalNodes(container.children, nodes));
}

const WRAPPERS = "div, section, article, blockquote, ul, ol, table, thead, tbody, tr";
const onlyWraps = node => node.matches(WRAPPERS) && node.childElementCount > 0 &&
  [...node.childNodes].every(child => child.nodeType !== Node.TEXT_NODE || !child.data.trim());

// 文書では、一部だけが変わった入れ物も残し、その中の変わらない段落を残す。
// 入れ物に登録した処理は古いまま残るため、操作を持つ行の一覧には使わない。 pyfltr: allow-comment(外部制約)
export function mergeDocument(container, nodes) {
  const shown = [...container.children];
  const kept = equalNodes(shown, nodes);
  const left = shown.filter(node => !kept.includes(node) && onlyWraps(node));
  placeNodes(container, kept.map((node, index) => {
    if (node !== nodes[index] || !onlyWraps(node)) return node;
    const same = left.findIndex(existing => existing.cloneNode().isEqualNode(node.cloneNode()));
    if (same < 0) return node;
    const [wrapper] = left.splice(same, 1);
    mergeDocument(wrapper, [...node.children]);
    return wrapper;
  }));
}

export function renderWarnings(element, lines) {
  keepEqualNodes(element, lines.map((line) => {
    const row = document.createElement("div");
    row.textContent = line;
    return row;
  }));
  element.hidden = lines.length === 0;
}

// タブの表示とウィンドウのフォーカスは別々に変わる（PWAのウィンドウはフォーカスだけが変わる）。
// pyfltr: allow-comment(外部制約)
// 1回の復帰で両方が続けて届いた時は、先の1回だけで読み直す。読み直しを始めた後の変更は、更新通知で届く。
// pyfltr: allow-comment(判断の理由)
const SAME_RETURN_MS = 1000;

export function resyncWhenVisible(resync, {focus = true} = {}) {
  let started = null;
  const returned = ({type, timeStamp}) => {
    const repeated = started !== null && started.type !== type && timeStamp - started.timeStamp < SAME_RETURN_MS;
    started = repeated ? null : {type, timeStamp};
    if (!repeated) void resync();
  };
  document.addEventListener("visibilitychange", event => {
    if (document.visibilityState === "visible") returned(event);
    else started = null;
  });
  // 隠れたままの通知は数えない。読み直しは、この後の表示の通知で行う。 pyfltr: allow-comment(判断の理由)
  if (focus) globalThis.addEventListener?.("focus", event => { if (!document.hidden) returned(event); });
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

let timingsHeld = Promise.resolve();

export function holdTimings(until) {
  timingsHeld = until;
}

export function recordTiming(record) {
  pendingTimings.push({page: PAGE_ID, ...record});
  if (pendingTimings.length >= TIMING_BUFFER_LIMIT) flushTimings();
  else if (timingTimer === null) timingTimer = setTimeout(() => timingsHeld.then(() => flushTimings()), TIMING_FLUSH_MS);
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

// 開いてから、または別のアプリから戻ってから、画面の主な内容が出るまでの所要を記録する。
// 短く離れて戻った時は、前の内容が出たままで待ち時間がないため除く。 pyfltr: allow-comment(判断の理由)
const RETURN_AFTER_HIDDEN_MS = 10_000;
const openedScreen = document.body?.dataset?.screen;
let opened = !document.hidden ? {shown: false} : null;
let leftAt = null;
let returnedAt = null;

document.addEventListener("visibilitychange", () => {
  opened = null;
  if (document.hidden) {
    leftAt = performance.now();
    returnedAt = null;
  } else if (leftAt !== null && performance.now() - leftAt >= RETURN_AFTER_HIDDEN_MS) returnedAt = performance.now();
});

document.addEventListener("atk-screen-change", ({detail}) => {
  if (detail !== openedScreen) opened = null;
  returnedAt = null;
});

function recordShown(screen, operation, startedAt) {
  const narrow = matchMedia("(width <= 48rem)").matches;
  afterRender(endedAt => recordTiming({screen, operation, kind: "operation", narrow, total_ms: endedAt - startedAt}));
}

export function contentShown(screen, {kept = false} = {}) {
  if (kept) markShown(screen);
  if (screen !== document.body.dataset.screen) return;
  if (opened) {
    if (!opened.shown) recordShown(screen, kept ? "open-kept" : "open", 0);
    opened.shown = true;
    if (kept) return;
    recordShown(screen, "open-latest", 0);
    opened = null;
  } else if (returnedAt !== null && !kept) {
    recordShown(screen, "return-latest", returnedAt);
    returnedAt = null;
  }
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
  if (options.kept) return recoverRead(screen, url, options);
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

// 前回の内容を出している間の印。内容の位置を変えずに、スクロールしなくても目に入る所へ重ねる（`app.css`の`.kept-loading`）。
// pyfltr: allow-comment(判断の理由)
export function showKeptLoading(place, label) {
  const mark = loadingState(label);
  mark.className = "inline-loading kept-loading";
  place.append(mark);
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

// icons.svgのアイコン。形を2つ以上渡すと同じ場所に重ねるので、見せる形はCSSで選ぶ。 pyfltr: allow-comment(判断の理由)
export function appIcon(...names) {
  const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  icon.classList.add("app-icon");
  icon.setAttribute("aria-hidden", "true");
  icon.append(...names.map(name => {
    const shape = document.createElementNS(icon.namespaceURI, "use");
    shape.setAttribute("href", `#icon-${name}`);
    return shape;
  }));
  return icon;
}

export function attachScrollEdges(scroller, toolbar, observed, options = {}) {
  const group = document.createElement("span");
  group.className = "ui-actions";
  const move = (label, bottom) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "button-secondary";
    if (options.icons) {
      button.classList.add("button-icon");
      button.setAttribute("aria-label", label);
      button.dataset.tooltip = label;
      button.append(appIcon(bottom ? "chevrons-down" : "chevrons-up"));
    } else button.textContent = label;
    button.addEventListener("click", () => {
      if (button.getAttribute("aria-disabled") === "true") return;
      if (bottom) options.beforeEnd?.();
      const area = options.scrollArea?.() ?? scroller;
      area.scrollTop = bottom ? area.scrollHeight : 0;
    });
    group.append(button);
  };
  move("先頭へ", false);
  move("末尾へ", true);
  toolbar.append(group);
  const update = () => {
    const area = options.scrollArea?.() ?? scroller;
    const disabled = !area.clientHeight || !(options.hasMore?.() || area.scrollHeight > area.clientHeight + 1);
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
