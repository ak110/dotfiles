import {
  BASE_PATH, interruptedByShutdown, newRequestId, pause, recoveryDelay, requireAnswer, unansweredText, withNextAction
} from "./common.js";

// 途絶えた接続に乗った要求は、上限がないとブラウザーが切断に気付くまで終わらない。 pyfltr: allow-comment(外部制約)
const RESEND_TIMEOUT_MS = 30_000;
const unansweredKey = () => `atk:${BASE_PATH}:unanswered-writes`;
// 長く残すと、ほかの端末が元へ戻した後の同じ操作にも、前の結果を示す。 pyfltr: allow-comment(判断の理由)
const KEEP_UNANSWERED_MS = 3_600_000;
const PAGE_KEEP_MS = 600_000;
const ADDING_PATHS = ["/api/entries", "/api/entries/batch", "/api/entries/answer"];
const VERSION_FIELDS = new Set(["expected_content", "expected", "state"]);
const SEND_ATTEMPTS = 4;
const SINGLE_BODY_LENGTH = 16_384;
const PART_BYTES = 65_536;
const MAX_PART_BYTES = 1_048_576;

function fetchWithin(timeoutMs, url, options) {
  return fetch(url, {...options, signal: AbortSignal.timeout(timeoutMs)}).then(async response => {
    if (response.status !== 204) await response.clone()[response.ok ? "json" : "arrayBuffer"]();
    return response;
  }).catch(error => {
    throw new Error("応答がありません。", {cause: error});
  });
}

async function resendUntilAnswered(send, onResend) {
  for (let attempt = 1; ; attempt += 1) {
    try {
      return requireAnswer(await send());
    } catch (error) {
      if (attempt === SEND_ATTEMPTS) throw error;
      onResend?.();
      await pause(recoveryDelay(attempt));
    }
  }
}

async function uploadParts(bytes, onResend) {
  const id = newRequestId();
  let size = PART_BYTES;
  for (let offset = 0; offset < bytes.length;) {
    let sent, started;
    const response = await resendUntilAnswered(() => {
      const part = bytes.slice(offset, offset + size);
      sent = part.length;
      started = performance.now();
      return fetchWithin(RESEND_TIMEOUT_MS, `${BASE_PATH}/api/request-parts/${id}/${offset}`, {
        method: "PUT", headers: {"Content-Type": "application/octet-stream"}, body: part,
      });
    }, () => {
      size = PART_BYTES;
      onResend?.();
    });
    if (!response.ok) return {response};
    offset += sent;
    size = performance.now() - started < 2_000 ? Math.min(size * 2, MAX_PART_BYTES) : PART_BYTES;
  }
  return {id};
}

let unanswered = null;
const pageWrites = new Map();

function readUnanswered() {
  if (unanswered) return unanswered;
  try {
    unanswered = JSON.parse(localStorage.getItem(unansweredKey())) ?? {};
  } catch {
    unanswered = {};
  }
  return unanswered;
}

function changeUnanswered(target, write) {
  const kept = Object.entries(readUnanswered()).filter(([key, {sentAt}]) => key !== target && Date.now() - sentAt < KEEP_UNANSWERED_MS);
  unanswered = Object.fromEntries(write ? [...kept, [target, write]] : kept);
  try {
    localStorage.setItem(unansweredKey(), JSON.stringify(unanswered));
  } catch {
    return;
  }
}

window.addEventListener("storage", ({key}) => {
  if (key === unansweredKey()) unanswered = null;
});

export const isUnanswered = filename => Object.entries(readUnanswered())
  .some(([key, {sentAt}]) => JSON.parse(key)[0] === filename && Date.now() - sentAt < KEEP_UNANSWERED_MS);

// 入力の内容を端末に残さないように、要約だけを控える。HTTPの画面では`crypto.subtle`を使えない。 pyfltr: allow-comment(外部制約)
function digest(text) {
  let high = 0xdeadbeef, low = 0x41c6ce57;
  for (let index = 0; index < text.length; index += 1) {
    const code = text.charCodeAt(index);
    high = Math.imul(high ^ code, 2654435761);
    low = Math.imul(low ^ code, 1597334677);
  }
  return `${(high >>> 0).toString(36)}-${(low >>> 0).toString(36)}-${text.length}`;
}

function startWrite(url, body, context) {
  let payload;
  try {
    payload = JSON.parse(body ?? "null");
  } catch {
    payload = body;
  }
  const item = payload?.filenames ?? payload?.filename ?? url.match(/[^/]+\.md(?=\/|$)/)?.[0];
  const adding = ADDING_PATHS.some(path => url.endsWith(path));
  const content = digest(JSON.stringify([url, payload, context], (key, value) => VERSION_FIELDS.has(key) ? undefined : value));
  // 追加と回答だけは、ほかの操作を挟んでも控えを残す。二重の実行を、サーバーが競合として断れない。 pyfltr: allow-comment(判断の理由)
  const target = JSON.stringify([...[item ?? url].flat(), adding ? content : ""]);
  // 取り込みや同期は、同じ内容で何度も押す操作である。開き直した後の1回は、新しい操作として実行する。 pyfltr: allow-comment(判断の理由)
  const inPage = item === undefined && !adding;
  const previous = inPage ? pageWrites.get(target) : readUnanswered()[target];
  const keep = inPage ? PAGE_KEEP_MS : KEEP_UNANSWERED_MS;
  if (previous?.content === content && Date.now() - previous.sentAt < keep) return {...previous, target, resent: true};
  const write = {id: newRequestId(), content, sentAt: Date.now()};
  if (inPage) pageWrites.set(target, write);
  else changeUnanswered(target, write);
  return {...write, target, resent: false};
}

export function forgetWrite({id, target}) {
  if (pageWrites.get(target)?.id === id) pageWrites.delete(target);
  if (readUnanswered()[target]?.id === id) changeUnanswered(target);
}

// 送った書き込みの答えだけを尋ねる。サーバーに控えがなければ`null`を返し、書き込みは実行させない。
// 控えは、答えを使う側が消す。使われなかった答えの控えを消すと、同じ操作の押し直しが別の書き込みになる。
// pyfltr: allow-comment(判断の理由)
export async function askWrite(write) {
  const response = await fetchWithin(RESEND_TIMEOUT_MS, `${BASE_PATH}/api/write-answers/${write.id}`, {});
  const kept = response.headers.get("X-Atk-Write-Answer");
  if (kept === "none") return null;
  if (kept !== "kept") throw new Error(`HTTP ${response.status}`);
  return response;
}

export async function writeRequest(url, {answer, context, ...options} = {}) {
  if (answer) return answer;
  const write = startWrite(url, options.body, context);
  try {
    const response = await sendWrite(write, url, options);
    // 停止時の503は保存後にも届く。再起動後の409は再送を断った応答なので、次は新しく送れる。 pyfltr: allow-comment(判断の理由)
    if (response.status === 503 && interruptedByShutdown(await response.clone().json().catch(() => null))) return response;
    forgetWrite(write);
    return response;
  } catch (error) {
    throw Object.assign(error, {write: {id: write.id, target: write.target}});
  }
}

async function sendWrite(write, url, {timeoutMs = RESEND_TIMEOUT_MS, onResend, ...options}) {
  let request = options;
  if ((options.body?.length ?? 0) > SINGLE_BODY_LENGTH) {
    const bytes = new TextEncoder().encode(options.body);
    const {id, response} = await uploadParts(bytes, onResend);
    if (response) return response;
    request = {...options, body: undefined, headers: {...options.headers, "X-Atk-Request-Parts": `${id};${bytes.length}`}};
  }
  return resendUntilAnswered(() => {
    const headers = {...request.headers, "X-Atk-Write-Id": write.id};
    if (write.resent) headers["X-Atk-Write-Age"] = String(Math.max(0, Date.now() - write.sentAt));
    write.resent = true;
    return fetchWithin(timeoutMs, url, {...request, headers});
  }, onResend);
}

export async function settleAnswer(sending, {action = "", check = ""} = {}) {
  let response, payload;
  try {
    response = requireAnswer(await sending);
    payload = response.status === 204 ? {} : await (response.ok ? response.json() : response.json().catch(() => ({})));
  } catch (error) {
    return {state: "unknown", error, message: unansweredText(`${action}た`, check)};
  }
  const {status} = response;
  if (response.ok) return {state: "done", status, payload};
  const reason = withNextAction(payload.error || `サーバーが処理できませんでした（HTTP ${status}）。`, payload.next_action);
  if (interruptedByShutdown(payload)) return {state: "unknown", status, payload, reason, message: reason};
  return {state: "refused", status, payload, reason, message: `${action}ませんでした: ${reason}`};
}
