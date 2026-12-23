import {BASE_PATH, newRequestId, pause, recoveryDelay, requireAnswer} from "./common.js";

// 書き込みの応答を待つ上限。途絶えた接続に乗った要求は、上限がないとブラウザーが切断に気付くまで終わらない。 pyfltr: allow-comment
const WRITE_TIMEOUT_MS = 120_000;
// 送り直してよい要求は短く待ち、4回で約2分にする。 pyfltr: allow-comment
const RESEND_TIMEOUT_MS = 30_000;
const SEND_ATTEMPTS = 4;
// この長さを超える本文は、遅い回線でも1回分が上限までに終わる大きさから始めて、分けて送る。 pyfltr: allow-comment
const SINGLE_BODY_LENGTH = 16_384;
const PART_BYTES = 65_536;
const MAX_PART_BYTES = 1_048_576;

function fetchWithin(timeoutMs, url, options) {
  // ブラウザーの時間切れの例外は、画面が文を書き換えられない。 pyfltr: allow-comment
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

// 本文を分けて送り、サーバーに預けた識別子を返す。断られたら、その応答を返す。 pyfltr: allow-comment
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
    // 速い回線では往復の回数を減らす。 pyfltr: allow-comment
    size = performance.now() - started < 2_000 ? Math.min(size * 2, MAX_PART_BYTES) : PART_BYTES;
  }
  return {id};
}

// 書き込みの要求。二重に行うと困るため送り直さず、上限を過ぎたら応答が届かなかった時の失敗にする。 pyfltr: allow-comment
// `creation`（`id`・`onResend`）を渡した追加だけは、サーバーが同じIDの2回目以降へ1回目の結果を返すため、自動で送り直す。 pyfltr: allow-comment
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
    // 送り直しには最初に送ってからの時間を添え、間に再起動したサーバーに追加させない。 pyfltr: allow-comment
    if (creation.sentAt) headers["X-Atk-Creation-Age"] = String(Math.max(0, Date.now() - creation.sentAt));
    creation.sentAt ??= Date.now();
    return fetchWithin(RESEND_TIMEOUT_MS, url, {...request, headers});
  }, creation.onResend);
}
