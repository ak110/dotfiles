import {BASE_PATH, ENCRYPTED_TRANSPORT, holdTimings} from "./common.js";

// 端末がページの裏で通信を止めると、開いていた接続は、切断の知らせがないまま応答しなくなることがある。
// ブラウザーはその接続を使い回し、同時接続の枠（HTTP/1.1では6本）からも外さない。 pyfltr: allow-comment(外部制約)
const CONNECTION_LIMIT = 6;
const CHECK_TIMEOUT_MS = 3000;
const MAX_CHECKS = 2;
// 短く離れて戻るたびに送り直すと、応答に数十秒かかる読み取りが終わらないため、1つの読み取りで1回だけにする。
// pyfltr: allow-comment(判断の理由)
const RESEND_AFTER_HIDDEN_MS = 10_000;

let ready = Promise.resolve();
let returns = 0;
let hiddenAt = Infinity;
const unanswered = new Set();

export async function connectionsReady() {
  let awaited;
  do {
    awaited = ready;
    await awaited;
  } while (awaited !== ready);
}

export async function sendWhenConnected(send, signal) {
  for (let resent = false; ; resent = true) {
    await connectionsReady();
    signal?.throwIfAborted();
    const resumed = new AbortController();
    const read = {resumed, resent};
    unanswered.add(read);
    try {
      return await send(resumed.signal);
    } catch (error) {
      if (!resumed.signal.aborted) throw error;
    } finally {
      unanswered.delete(read);
    }
  }
}

// 使い回しを待つ接続は画面から閉じられない。枠の数だけ同時に送り、応答しない接続を時間切れで閉じさせる。
// pyfltr: allow-comment(外部制約)
async function connectionsAnswer() {
  const signal = AbortSignal.timeout(CHECK_TIMEOUT_MS);
  let answered = true;
  await Promise.all(Array.from({length: CONNECTION_LIMIT}, () =>
    fetch(`${BASE_PATH}/api/runtime-identity`, {cache: "no-store", signal})
      .then(response => response.arrayBuffer())
      .catch(() => { answered = false; })));
  return answered;
}

// ブラウザーは、画面が要求を打ち切ってもService Workerへ伝えないため、別に知らせる。 pyfltr: allow-comment(外部制約)
function releaseConnections() {
  resendReads();
  if (ENCRYPTED_TRANSPORT) navigator.serviceWorker?.controller?.postMessage({type: "pytilpack-transport-release-reads"});
  document.dispatchEvent(new CustomEvent("atk-connections-lost"));
}

function resendReads({once = false} = {}) {
  for (const {resumed, resent} of unanswered) {
    if (!once || !resent) resumed.abort();
  }
}

// 応答中の読み取りと更新通知を打ち切り、`until`が終わってから送り直す。所要時間の送信も待たせる。 pyfltr: allow-comment(判断の理由)
export function holdConnections(until) {
  ready = until;
  holdTimings(until);
  releaseConnections();
}

async function recover() {
  returns += 1;
  const current = returns;
  for (let count = 0; count < MAX_CHECKS; count += 1) {
    if (await connectionsAnswer() || current !== returns) return;
    releaseConnections();
  }
}

// 表に戻った時の読み直しより先に始め、読み直しを確認の後へ回す。 pyfltr: allow-comment(判断の理由)
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") {
    hiddenAt = Date.now();
    return;
  }
  resendReads({once: !(Date.now() - hiddenAt >= RESEND_AFTER_HIDDEN_MS)});
  hiddenAt = Infinity;
  ready = recover();
}, {capture: true});
