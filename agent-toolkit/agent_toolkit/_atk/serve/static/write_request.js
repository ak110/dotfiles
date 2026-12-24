import {
  BASE_PATH, interruptedByShutdown, newRequestId, pause, recoveryDelay, requireAnswer, unansweredText, withNextAction
} from "./common.js";

// 途絶えた接続に乗った要求は、上限がないとブラウザーが切断に気付くまで終わらない。 pyfltr: allow-comment(外部制約)
const WRITE_TIMEOUT_MS = 120_000;
const RESEND_TIMEOUT_MS = 30_000;
const SEND_ATTEMPTS = 4;
const SINGLE_BODY_LENGTH = 16_384;
const PART_BYTES = 65_536;
const MAX_PART_BYTES = 1_048_576;

function fetchWithin(timeoutMs, url, options) {
  return fetch(url, {...options, signal: AbortSignal.timeout(timeoutMs)}).catch(error => {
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

export async function writeRequest(url, {timeoutMs = WRITE_TIMEOUT_MS, creation, ...options} = {}) {
  let request = options;
  if ((options.body?.length ?? 0) > SINGLE_BODY_LENGTH) {
    const bytes = new TextEncoder().encode(options.body);
    const {id, response} = await uploadParts(bytes, creation?.onResend);
    if (response) return response;
    request = {...options, body: undefined, headers: {...options.headers, "X-Atk-Request-Parts": `${id};${bytes.length}`}};
  }
  if (!creation) return fetchWithin(timeoutMs, url, request);
  return resendUntilAnswered(() => {
    const headers = {...request.headers, "X-Atk-Creation-Id": creation.id};
    if (creation.sentAt) headers["X-Atk-Creation-Age"] = String(Math.max(0, Date.now() - creation.sentAt));
    creation.sentAt ??= Date.now();
    return fetchWithin(RESEND_TIMEOUT_MS, url, {...request, headers});
  }, creation.onResend);
}

export async function settleAnswer(sending, {action = "", check = ""} = {}) {
  let response, payload;
  try {
    response = requireAnswer(await sending);
    payload = await (response.ok ? response.json() : response.json().catch(() => ({})));
  } catch (error) {
    return {state: "unknown", error, message: unansweredText(`${action}た`, check)};
  }
  const {status} = response;
  if (response.ok) return {state: "done", status, payload};
  const reason = withNextAction(payload.error || `サーバーが処理できませんでした（HTTP ${status}）。`, payload.next_action);
  if (interruptedByShutdown(payload)) return {state: "unknown", status, payload, reason, message: reason};
  return {state: "refused", status, payload, reason, message: `${action}ませんでした: ${reason}`};
}
