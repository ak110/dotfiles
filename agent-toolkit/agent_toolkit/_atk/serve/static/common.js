// 3画面（ワークアイテム・計画ファイル・セッション）が同じ役割で使う処理と設定値。
// 画面ごとの差（取得するAPI、一覧の項目の描画、画面固有の操作）は、各画面が引数の関数として渡す。

import {focusScreenContent} from "./shell.js";
import {writeRequest} from "./write_request.js";

// 要求ごとに変わる値はHTMLへ埋め込んだJSONブロックから読む。資産ファイルは要求ごとに変わらないためである。
const bootstrap = readBootstrap();

// X-Forwarded-Prefixの値。未設定または不正な値の場合は空文字列とする。全てのfetchとEventSourceのURLの先頭へ付ける。
export const BASE_PATH = typeof bootstrap.base_path === "string" ? bootstrap.base_path : "";
export const INITIAL_HOSTS = bootstrap.remote_hosts ?? [];
export const SERVE_HOST = bootstrap.host_name || location.hostname;
export const WI_ROOT = bootstrap.wi_root || "WI保存元";
// アプリケーション層の暗号化（`atk config`の`serve_encrypted_transport`）が有効か。 pyfltr: allow-comment
export const ENCRYPTED_TRANSPORT = bootstrap.encrypted_transport === true;

export function isTransportWorker(worker) {
  return Boolean(worker) && new URL(worker.scriptURL).pathname === `${BASE_PATH}/__transport/sw.js`;
}

// 暗号化を無効へ戻した後も、残った暗号化のService Workerがこの画面の通信を中継しているか。登録を解除して読み直す。 pyfltr: allow-comment
// 読み直す前に始めた更新通知の購読は、Service Workerの側に約5秒残り、同時接続の上限（6本）を埋めて次の画面の取得を止める。 pyfltr: allow-comment
// このため、読み直す画面では購読を始めない。 pyfltr: allow-comment
export const LEAVING_TRANSPORT = !ENCRYPTED_TRANSPORT && isTransportWorker(globalThis.navigator?.serviceWorker?.controller);
if (LEAVING_TRANSPORT) {
  void navigator.serviceWorker.getRegistration()
    .then(registration => registration?.unregister())
    .then(() => location.reload());
}

export const ATTACHMENT_LIMITS = bootstrap.attachment_limits;
// この画面のログインに使ったパスキーのID。`serve_auth`が無効なら空。 pyfltr: allow-comment
export const SIGNED_IN_PASSKEY = bootstrap.signed_in ?? "";

// 停止で打ち切った要求か。保存が終わっている場合があるため、失敗と言い切る前置きを付けない。 pyfltr: allow-comment
export function interruptedByShutdown(payload) {
  return payload?.code === "shutdown";
}

// 開いたままの画面より新しい資産をサーバーが配る時は、未送信・未保存の書きかけが無い時点で画面を読み直す。 pyfltr: allow-comment
let assetsChanged = false;
// 欄と、書きかける前の値。保存値を`data-initial-value`に持つ欄は、そちらと比べる。 pyfltr: allow-comment
const originals = new Map();
const controlValue = control => ["checkbox", "radio"].includes(control.type) ? control.checked : control.value;
function isDraft(control) {
  // ダイアログは表示へ戻す時に入力を捨てるため、見えない欄は書きかけではない。保存値を持つ欄は、隠しても入力を保つ。 pyfltr: allow-comment
  if (!control.isConnected) return false;
  if (control.closest("dialog") && control.dataset.initialValue === undefined && !control.checkVisibility()) return false;
  // 検索・絞り込み・表示の切り替えの欄（`data-view-only`）は、読み直しても依頼や設定を失わない。 pyfltr: allow-comment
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
// 本文の値に表れない変更（添付など）も、保存するまで読み直しで失わせない。 pyfltr: allow-comment
export function markEdited(control) {
  originals.set(control, null);
  syncUnloadWarning();
}
// 書きかけをブラウザーに残せたか。残せた欄は、離れても次に開いた時に戻るため、離脱を確かめない。 pyfltr: allow-comment
export function markDraftKept(control, kept) {
  if (kept) control.dataset.draftKept = "";
  else delete control.dataset.draftKept;
  syncUnloadWarning();
}
// 今の値を、書きかける前の値にする。 pyfltr: allow-comment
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
// 残せない書きかけ（秘密の値、ブラウザーに保存できなかった入力）を失う再読込やタブの終了を、ブラウザーに確かめさせる。 pyfltr: allow-comment
// 常に登録するとbfcacheが使われないため、残せない書きかけがある間だけ登録する。 pyfltr: allow-comment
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
  // 応答が届かない時の理由はブラウザーごとの英語の文なので、読める文に替える。 pyfltr: allow-comment
  const response = await nativeFetch(...args).catch(error => {
    if (error.name === "AbortError") throw error;
    throw new Error(`${SERVE_HOST}から応答がありませんでした。`, {cause: error});
  });
  // ログインが切れたら、書きかけが無い時だけ読み直してログイン画面を出す。書きかけがある間は、応答の案内を各操作が示す。 pyfltr: allow-comment
  if (response.headers.get("X-Atk-Login") && !hasDraft()) location.reload();
  const served = response.headers.get("X-Atk-Assets");
  if (bootstrap.assets && served && served !== bootstrap.assets) {
    assetsChanged = true;
    reloadForNewAssets();
  }
  return response;
};
// 途中で切れた応答や、前段のプロキシが返すHTMLを読めない時の理由も、同じく読める文に替える。 pyfltr: allow-comment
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

// 全画面の人向けの時刻表示はこの関数を通し、ブラウザーのローカル時刻で示す。 pyfltr: allow-comment
// pyfltr: allow-comment リポジトリの略称。短縮名が無ければURLの/区切りの末尾を使い、WI画面と設定画面で同じ名前を出す。
export function repositoryShortName(repo, shortName = "") {
  return shortName || (typeof repo === "string" ? repo.split("/").at(-1) : "") || "";
}

// pyfltr: allow-comment 値は`atk config show`と同じ表記（true/false、auto、配列はJSON）で示し、和訳しない。CLIが空欄で示す空の値だけを言葉で示す。
export function valueLabel(key, item, value) {
  if (value == null || value === "") return "未指定";
  return String(value);
}

const USD_FORMAT = new Intl.NumberFormat("ja-JP", {
  style: "currency", currency: "USD", currencyDisplay: "code", minimumFractionDigits: 2, maximumFractionDigits: 4,
});

// pyfltr: allow-comment 費用は小数2〜4桁で示し、週予算と使用額を比べるときだけ整数で示す。
export function formatUsd(value, {whole = false} = {}) {
  if (!Number.isFinite(value)) return "—";
  if (whole) return `USD ${Math.round(value)}`;
  if (value > 0 && value < 0.0001) return "USD 0.0001未満";
  return USD_FORMAT.format(value);
}

// pyfltr: allow-comment CLI（`atk wi show`・`atk wi list`）が日時を出す形（秒まで・時差付きのISO8601）。保存値を持たない日時をCLIの表記に並べる時に使う。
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

// pyfltr: allow-comment 識別子（コマンド・日時・ホスト名・キーなど）は全画面でこの2つの関数を通し、途中で折らない（行に収まらない長さの時だけ要素の中で折る。規則はapp.cssの.identifier）。
export function identifierElement(text, tag = "span") {
  const element = document.createElement(tag);
  element.className = "identifier";
  element.textContent = text;
  return element;
}

// pyfltr: allow-comment 日本語の文に埋め込まれた英数字の連なり（コマンド、日時、理由のコードなど）を識別子として包む。
// pyfltr: allow-comment 識別子を次の行へ送る時に行末へ開き括弧、行頭へ閉じ括弧・句読点が残らないよう、直前の開き括弧と直後の閉じ括弧・句読点を同じ単位にまとめる。
// pyfltr: allow-comment 連なりは区切りの記号（「未確認: …」の`:`など）から始めず、英数字を含まない連なりは識別子にしない。
const IDENTIFIER_RUN = /([（「『【〔［｛〈《]*)((?![:;,.!?)\]}])[\x21-\x7e](?:[\x20-\x7e]*[\x21-\x7e])?)([）」』】〕］｝〉》、。，．：；！？]*)/g;

export function textWithIdentifiers(text) {
  const source = String(text ?? "");
  const nodes = [];
  let last = 0;
  for (const match of source.matchAll(IDENTIFIER_RUN)) {
    const [whole, opening, identifier, closing] = match;
    // pyfltr: allow-comment 記号だけの連なり（「要因 - なし」の`-`など）は識別子にせず、文の一部として扱う。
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

// 理由の文言は変えずに、先頭へ画面・ホスト・対象を添える。呼び出す画面は対象の表示名を渡す。
export function diagnostic(screen, host, target, reason) {
  return `［${screen} / ${host} / ${target}］${reason}`;
}

function readBootstrap() {
  const element = document.getElementById("serve-bootstrap");
  return element ? JSON.parse(element.textContent) : {};
}

const updateErrors = new Map();
const updateStatus = document.getElementById("update-status");

const updateTimes = new Map();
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

// 読み取りの失敗の文に続けて、表示中の内容への影響と、直らない時の確かめ方を示す。 pyfltr: allow-comment
// 場所の切り替えは自動でやり直さず、文に理由が入っているため付けない。 pyfltr: allow-comment
function updateAdvice(keys) {
  if (keys.includes("place")) return "";
  const host = keys.every(key => key.startsWith("host:")) && keys[0]?.slice("host:".length);
  const next = host ? `${host}の電源とSSHの接続を確かめてください。` :
    keys.every(key => key === "sync") ? "「再取得」を押して、表示される原因を確かめてください。" :
    `${SERVE_HOST}で「atk serve」が動いているか確かめてください。`;
  return `表示は最新でないことがあります。自動でやり直しています。続く時は、${next}`;
}

// 書き込みの応答が届かなかった時の文。処理が済んだ場合があるため失敗と言い切らず、二重に行わないための確かめ方を示す。 pyfltr: allow-comment
export function unansweredText(action, check) {
  return `${action}か確かめられません。${SERVE_HOST}から応答がありませんでした。${check}`;
}

// リバースプロキシが返す、`atk serve`のJSONでない502・503・504を、応答が届かなかった時と同じ失敗にする。 pyfltr: allow-comment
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

function renderUpdateStatus() {
  if (!updateStatus) return;
  const screen = document.body.dataset.screen;
  const retrying = updateRetriesInProgress.has(screen);
  const failures = [...(updateErrors.get(screen)?.values() ?? [])];
  const button = updateStatus.querySelector("button");
  const panel = document.getElementById(`screen-${screen}`);
  const dialog = [...document.querySelectorAll("dialog[open]")].at(-1);
  const anchor = panel?.querySelector(".app-header");
  const retryFocused = document.activeElement === button;
  if (dialog && updateStatus.parentElement !== dialog) dialog.prepend(updateStatus);
  if (!dialog && anchor && anchor.nextElementSibling !== updateStatus) anchor.after(updateStatus);
  setBusy(button, retrying);
  // 帯が出ている間だけ隠れる操作（利用枠の再取得）へも戻せるよう、先に帯を消す。 pyfltr: allow-comment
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
  const messages = [...new Set(failures.map(error => error.message))];
  // 再取得の間も失敗の文を残す。短い文へ替えると、狭い幅で帯の行数が変わり、押したボタンが動く。 pyfltr: allow-comment
  updateStatus.querySelector("[data-update-retrying]").textContent = retrying ? "再取得しています。" : "";
  const message = messages.length > 1 && !failures.some(item => item.stale) ? "一部の情報を更新できません。" : messages.join(" ");
  if (status.textContent !== message) status.textContent = message;
  const advice = updateStatus.querySelector("[data-update-advice]");
  // 再取得の間に消すと欄が縮み、押したボタンが動くため、失敗が解消するまで残す。 pyfltr: allow-comment
  if (advice) advice.textContent = !failures.length ? "" : updateAdvice([...updateErrors.get(screen).keys()]);
  button.onclick = () => {
    if (retrying) return;
    rememberRetryFocus();
    for (const history of readFailures.values()) {
      if (history.screen === screen) history.next = Date.now();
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
  const entry = {count, pending: false, timer: setTimeout(run, delay)};
  displayedRetries.set(id, entry);
  return () => run(manual);
}

export function setDisplayedReadError(screen, key, message, retry, manual = retry) {
  setUpdateError(screen, key, message, retryDisplayedRead(screen, key, retry, manual));
}

export function setUpdateError(screen, key, message, retry) {
  if (!updateErrors.has(screen)) updateErrors.set(screen, new Map());
  const errors = updateErrors.get(screen);
  const historyKey = JSON.stringify([screen, key]);
  if (message) {
    errors.set(key, {message, retry, stale: updateTimes.has(historyKey)});
  } else {
    stopDisplayedRetry(screen, key);
    errors.delete(key);
    updateTimes.delete(historyKey);
  }
  renderUpdateStatus();
}

export function recordUpdateSuccess(screen, key) {
  setUpdateError(screen, key);
  const historyKey = JSON.stringify([screen, key]);
  if (updateTimes.size >= 256) updateTimes.delete(updateTimes.keys().next().value);
  updateTimes.set(historyKey, Date.now());
}

document.addEventListener("atk-screen-change", renderUpdateStatus);

const reads = new Map();
const readFailures = new Map();
export const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

// pyfltr: allow-comment 共有する利用側が残っている間は、個別の中止で通信を止めない。
export function recoverRead(screen, url, options = {}, timeoutMs = 45_000) {
  const {signal, fresh, ...requestOptions} = options;
  if (signal?.aborted) return Promise.reject(signal.reason);
  const headers = new Headers(options.headers);
  headers.delete("X-Atk-Request-Id");
  const key = JSON.stringify([screen, url, options.method ?? "GET", options.body, [...headers], timeoutMs]);
  let read = reads.get(key);
  // 変更通知を受けた読み取りは、進行中の応答を共有せず完了後の1回を共有する。  // pyfltr: allow-comment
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
        if (history) {
          await pause(Math.max(0, history.next - Date.now()));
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

// pyfltr: allow-comment 自動更新の失敗は、表示中の値がこの時間内に取得したものなら知らせない。回線の一時的な乱れでは画面を変えず、値が古くなった時だけ知らせる。
const QUIET_FAILURE_MS = 30 * 60_000;

export function recentlyObserved(at) {
  return Number.isFinite(at) && Date.now() - at < QUIET_FAILURE_MS;
}

// pyfltr: allow-comment 自動更新は、失敗と判定する前に間隔を空けて読み直す。ユーザーの再取得は、結果をすぐ返すため1回だけ読む。
export async function readWithRetries(read, {manual = false, retryable = () => true} = {}) {
  for (const delay of manual ? [] : [1500, 3000]) {
    try {
      const result = await read();
      if (!result?.error) return result;
    } catch (error) {
      if (!retryable(error)) throw error;
    }
    await pause(delay);
  }
  return read();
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
  return run;
}

const DEFAULT_STALL_MS = 45000;

// SSEの無通信を判定する時間。サーバーがheartbeat間隔の3回分として埋め込む。
function stallMs() {
  const value = bootstrap.stall_ms;
  return Number.isFinite(value) && value > 0 ? value : DEFAULT_STALL_MS;
}

// SSEを購読する。接続の確立、heartbeat、通知のいずれも届かない時間が閾値を超えたら再接続する。
// サーバーのheartbeatはスクリプトから観測できる名前付きイベント`heartbeat`で届く。
// コメント行のheartbeatは`EventSource`がスクリプトへ渡さないため、接続が途中で止まっても検知できない。
// `handlers`は`open`・`message`・`error`と、画面が受け取る名前付きイベント名から処理への対応を持つ。
// 再接続した接続でも同じ処理を登録し、確立時の`open`で各画面が再同期する。
// bfcacheへ入る前に接続を閉じ、復帰時に再接続する。ページ遷移時にブラウザーがストリームを終端なしで
// 切断するとコンソールにERR_INCOMPLETE_CHUNKED_ENCODINGが残るためである。`beforeunload`はbfcacheを無効にするため使わない。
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

  function showDisconnect() {
    subscribed = false;
    failures += 1;
    // `EventSource`は応答の状態コードを渡さないため、ログイン切れで閉じられたかを別の取得で確かめる。 pyfltr: allow-comment
    void fetch(BASE_PATH + "/static/common.js", {method: "HEAD", cache: "no-store"}).catch(() => {});
    if (screen && failures >= 2) setUpdateError(screen, "sse", "更新情報を取得できません。", reconnect);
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
    else if (name === "retry" && source) reconnect();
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
    // pyfltr: allow-comment 3本のSSEをタブごとに開くと、HTTP/1.1で通常の取得や保存に使う接続が空かなくなる。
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
  globalThis.addEventListener?.("pagehide", close);
  globalThis.addEventListener?.("pageshow", (event) => { if (event.persisted) start(); });
  return {close, reopen: start};
}

// 名前の無い`message`イベントの本文をJSONとして解析し、`type`ごとの処理へ振り分ける。
// 解析できない本文と処理を持たない種類は`fallback`へ渡し、`fallback`が無ければ処理しない。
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

// 選択中の項目と候補が同じ項目かを返す。選択が持つ全ての識別項目の一致で判定する。
export function isSelected(selection, candidate) {
  return Boolean(selection) && Object.keys(selection).every((key) => selection[key] === candidate[key]);
}


// 一覧のコンテナーを`items`の順へ差分更新する。`render(item, existing)`は既存の項目のノード
// （無ければ`null`）を受け取り、表示するノードを返す。既存のノードを再利用すると、項目が多い一覧でも
// 入力中のフィルターやスクロール位置を乱さない。`data-key`を持たない子（番兵など）は対象にしない。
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

// 警告の行を表示する。行が無ければ警告欄を隠す。
export function renderWarnings(element, lines) {
  element.replaceChildren(...lines.map((line) => {
    const row = document.createElement("div");
    row.textContent = line;
    return row;
  }));
  element.hidden = lines.length === 0;
}

// タブが表示された状態へ戻った時点で`resync`を呼ぶ。`focus`が真ならウィンドウのフォーカス時にも呼ぶ。
// バックグラウンドのタブは通知の処理が遅れ、表示が古いまま残るためである。
// タブの表示とウィンドウのフォーカスは別々に変わる（PWAのウィンドウはフォーカスだけが変わる）。
export function resyncWhenVisible(resync, {focus = true} = {}) {
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") void resync();
  });
  if (focus) globalThis.addEventListener?.("focus", () => { void resync(); });
}

// 操作の所要を区間別にサーバーの記録（`serve/timings.jsonl`）へ送る。遅い操作の区間を後から判別するためである。
// 取得から本文の受信まで（fetch_ms）と、受信後に画面へ反映されるまで（render_ms）を分け、リクエストIDでサーバーの記録と対応付ける。  // pyfltr: allow-comment
// 本文・検索語・入力値は送らない（URLはqueryを除いたパスだけを使う）。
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
  // 画面を閉じる時も送れる`sendBeacon`を優先し、使えない環境では通常の送信へ切り替える。記録の失敗は画面へ出さない。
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

// 本文の受信後、呼出し側の同期的な描画を終えた次の描画フレームの時刻で`done`を呼ぶ。
function afterRender(done) {
  setTimeout(() => {
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(() => done(performance.now()));
    else done(performance.now());
  }, 0);
}

// 操作の開始から結果の表示までを1件で記録する。呼出し側は結果の表示（ダイアログの開閉、一覧の再描画、
// 非同期の図の描画など）を終えてから`end`を呼び、次の描画フレームで所要を確定する。操作内の取得へ`timing`を
// 渡すと取得単位の記録に`operation_id`が付き、操作全体とサーバーのリクエスト記録（`request_id`）を対応付けられる。  // pyfltr: allow-comment
// 変更通知のように実行待ちを経た操作は、`startedAt`へ受信時刻を渡して待ち時間を含め、`queued_ms`にも分けて残す。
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
      afterRender((renderedAt) => recordTiming({
        screen, operation, kind: "operation", operation_id: operationId, outcome, ...fields,
        ...(now > started ? {queued_ms: now - started} : {}), total_ms: renderedAt - started,
      }));
    },
  };
}

// 所要を記録する`fetch`。`timing.operation`を省くとqueryを除いたパスを操作名にする。
// `timing.trigger`は契機（`click`・`sse`など）、`timing.notify_delay_ms`は変更通知の配信から受信まで、
// `timing.operation_id`は`beginOperation`が返す操作の識別子を渡す。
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
    // 画面が不要になったリクエストを中止した場合は、通信の失敗と区別して記録する。  // pyfltr: allow-comment
    const outcome = error?.name === "AbortError" ? "aborted" : "network-error";
    recordTiming({...base, outcome, total_ms: performance.now() - started});
    throw error;
  }
  let recorded = false;
  const finish = (bodyAt) => {
    if (recorded) return;
    recorded = true;
    afterRender((renderedAt) => recordTiming({
      ...base, status: response.status, fetch_ms: bodyAt - started, render_ms: renderedAt - bodyAt, total_ms: renderedAt - started,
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
      // 書き換えられない応答は本文の受信時刻を測れないため、ヘッダー受信の時点で記録する。
    }
  }
  if (!wrapped) finish(performance.now());
  return response;
}

// 変更通知の本文から配信時刻を読み、受信までの経過ミリ秒を返す。読めなければ`undefined`。
export function notifyDelayMs(event) {
  try {
    const published = JSON.parse(event?.data ?? "{}").published_at_ms;
    return Number.isFinite(published) ? Date.now() - published : undefined;
  } catch (_) {
    return undefined;
  }
}

// pyfltr: allow-comment 自ホストを先頭にし、遠隔のホストは取得が終わった順でなく設定順にする。
export function orderedHosts(remote, local = "") {
  const hosts = Array.isArray(remote) ? remote.filter(name => typeof name === "string" && name) : [];
  return [...new Set([local, ...hosts])];
}

// 処理中の操作。disabledにするとフォーカスが外れるため、aria-disabledで受け付けを止める。 pyfltr: allow-comment
// 画面・区画・一覧の最初の内容を待つ間の印。値や操作の1か所を待つ印は、文を添えた`inline-loading`を使う。 pyfltr: allow-comment
export function loadingState(label) {
  const mark = document.createElement("span");
  mark.className = "loading-state";
  mark.setAttribute("role", "progressbar");
  mark.setAttribute("aria-label", label);
  return mark;
}

// 処理中の印（回転）はapp.cssの`button[aria-busy="true"]`が、ボタンの外寸を保ったまま出す。 pyfltr: allow-comment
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
  // 呼び出し元の操作群（ui-actions）へ入れ子の操作群として足し、呼び出し元の操作と同じ間隔で並べる。 pyfltr: allow-comment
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
    // 検索を消す動きも同じ1回で行わせるため、既定の動作は止めない。 pyfltr: allow-comment
    field.setAttribute("data-dismissed", "");
  });
}
