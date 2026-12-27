import {BASE_PATH, ENCRYPTED_TRANSPORT, holdTimings} from "./common.js";

// 端末がページの裏で通信を止めると、開いていた接続は、切断の知らせがないまま応答しなくなることがある。
// ブラウザーはその接続を使い回し、同時接続の枠（HTTP/1.1では6本）からも外さない。 pyfltr: allow-comment(外部制約)
const CONNECTION_LIMIT = 6;
const CHECK_TIMEOUT_MS = 3000;
const MAX_CHECKS = 2;
const REQUEST_ID_HEADER = "x-pytilpack-transport-request-id";
const RELEASE_READ_MESSAGE = "pytilpack-transport-release-read";
// 短く離れて戻るたびに送り直すと、応答に数十秒かかる読み取りが終わらないため、1つの読み取りで1回だけにする。
// pyfltr: allow-comment(判断の理由)
const RESEND_AFTER_HIDDEN_MS = 10_000;

let ready = Promise.resolve();
let returns = 0;
let hiddenAt = Infinity;
let checking = null;
const unanswered = new Set();

export async function connectionsReady() {
  let awaited;
  do {
    awaited = ready;
    await awaited;
  } while (awaited !== ready);
}

export async function sendWhenConnected(send, signal, screen) {
  for (let resent = false; ; resent = true) {
    await connectionsReady();
    signal?.throwIfAborted();
    const resumed = new AbortController();
    const requestId = ENCRYPTED_TRANSPORT ? crypto.randomUUID() : null;
    const transportHeaders = requestId ? {[REQUEST_ID_HEADER]: requestId} : {};
    const read = {resumed, resent, requestId, screen, sentAt: Date.now()};
    unanswered.add(read);
    try {
      return await send(resumed.signal, transportHeaders);
    } catch (error) {
      if (!resumed.signal.aborted) throw error;
    } finally {
      unanswered.delete(read);
    }
  }
}

// 使い回しを待つ接続は画面から閉じられない。枠の数だけ同時に送り、応答しない接続を時間切れで閉じさせる。
// 空き枠が1本でも応答が進んでいる間は打ち切らず、直前の応答から無応答が続くときだけ接続断とみなす。
// pyfltr: allow-comment(外部制約)
async function connectionsAnswer(checkSignal) {
  const stall = new AbortController();
  let timer = setTimeout(() => stall.abort(), CHECK_TIMEOUT_MS);
  const resetTimer = () => {
    clearTimeout(timer);
    timer = setTimeout(() => stall.abort(), CHECK_TIMEOUT_MS);
  };
  const signal = AbortSignal.any([
    stall.signal,
    AbortSignal.timeout(CHECK_TIMEOUT_MS * CONNECTION_LIMIT),
    checkSignal,
  ]);
  let answered = true;
  try {
    await Promise.all(Array.from({length: CONNECTION_LIMIT}, () =>
      fetch(`${BASE_PATH}/api/runtime-identity`, {cache: "no-store", signal})
        .then(response => response.arrayBuffer())
        .then(resetTimer)
        .catch(() => { answered = false; })));
  } finally {
    clearTimeout(timer);
  }
  return checkSignal.aborted || answered;
}

// ブラウザーは、画面が要求を打ち切ってもService Workerへ伝えないため、別に知らせる。 pyfltr: allow-comment(外部制約)
function releaseConnections(transfer = []) {
  resendReads();
  if (ENCRYPTED_TRANSPORT) navigator.serviceWorker?.controller?.postMessage({type: "pytilpack-transport-release-reads"}, transfer);
  document.dispatchEvent(new CustomEvent("atk-connections-lost"));
}

// 暗号化した通信では、画面の側だけで打ち切ると、答えない要求がService Workerの接続の枠に残り、押すたびに増える。
// pyfltr: allow-comment(外部制約)
export function resendUnansweredReads(screen, sinceMs) {
  const stale = [...unanswered].filter(read => read.screen === screen && Date.now() - read.sentAt >= sinceMs);
  if (ENCRYPTED_TRANSPORT && stale.length) releaseConnections();
  else for (const read of stale) read.resumed.abort();
}

function resendReads({once = false} = {}) {
  for (const {resumed, resent, requestId} of unanswered) {
    if (!once || !resent) {
      resumed.abort();
      if (once && ENCRYPTED_TRANSPORT && requestId) {
        navigator.serviceWorker?.controller?.postMessage({type: RELEASE_READ_MESSAGE, requestId});
      }
    }
  }
}

// 受領を返さないService Workerでも切り替えを頼めるようにする。切り替え全体の期限とは別に受領だけを待つ。
// pyfltr: allow-comment(判断の理由)
const RELEASE_ACK_MS = 500;

export async function holdConnections(until) {
  ready = until;
  holdTimings(until);
  if (!ENCRYPTED_TRANSPORT || !navigator.serviceWorker?.controller) return releaseConnections();
  const {port1, port2} = new MessageChannel();
  const received = Promise.withResolvers();
  port1.onmessage = received.resolve;
  const timer = setTimeout(received.resolve, RELEASE_ACK_MS);
  try {
    releaseConnections([port2]);
    await Promise.race([received.promise, until]);
  } finally {
    clearTimeout(timer);
    port1.close();
  }
}

async function recover() {
  returns += 1;
  const current = returns;
  checking?.abort();
  const controller = new AbortController();
  checking = controller;
  try {
    for (let count = 0; count < MAX_CHECKS; count += 1) {
      if (await connectionsAnswer(controller.signal) || current !== returns) return;
      releaseConnections();
    }
  } finally {
    if (checking === controller) checking = null;
  }
}

// 表に戻った時の読み直しより先に始め、読み直しを確認の後へ回す。 pyfltr: allow-comment(判断の理由)
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") {
    hiddenAt = Date.now();
    checking?.abort();
    return;
  }
  resendReads({once: !(Date.now() - hiddenAt >= RESEND_AFTER_HIDDEN_MS)});
  hiddenAt = Infinity;
  ready = recover();
}, {capture: true});
