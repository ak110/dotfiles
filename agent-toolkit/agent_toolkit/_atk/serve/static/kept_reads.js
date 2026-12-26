import {BASE_PATH, SERVE_HOST} from "./common.js";

// 各画面が最初に出す読み取り。設定の応答は、古い値のまま保存するおそれがあるため控えない。
// pyfltr: allow-comment(判断の理由)
const OPENING_READS = /^\/api\/(?:entries|repos|branches|plans\/(?:files|root-info|root-status|host-status)|process-loop\/(?:status|reports|directives|repositories|transcript)|agents\/(?:hosts|list)|sessions\/list|usage)$/;
const KEEP_MS = 7 * 24 * 60 * 60_000;
const KEEP_COUNT = 60;
const WRITE_INTERVAL_MS = 5000;
const KEPT_AT = "X-Atk-Kept-At";

const waiting = new Map();
let writing = false;
let forgotten = false;
let pruned = false;

// 応答の途中で、サーバーがまだ集めていない値。控えると、次に開いた時に前回の内容を出せない。
// pyfltr: allow-comment(判断の理由)
const INCOMPLETE = /"pending": ?true|"state": ?"reading"/;

const cacheName = () => `atk-kept:${BASE_PATH}/`;

function pathOf(url) {
  return new URL(url, location.href).pathname.slice(BASE_PATH.length);
}

function isOpeningRead(url) {
  return OPENING_READS.test(pathOf(url)) && !/[?&](?:before|after)=/.test(url);
}

// 同じ`localhost`のURLが、つなぎ先の違う別のホストを指すことがある。 pyfltr: allow-comment(判断の理由)
function keyOf(url) {
  const key = new URL(url, location.href);
  key.searchParams.set("atk-kept-host", SERVE_HOST);
  return key.href;
}

export async function keptResponse(url) {
  const response = await (await caches.open(cacheName())).match(keyOf(url));
  if (!response || Date.now() - Number(response.headers.get(KEPT_AT)) >= KEEP_MS) throw new Error("前回の内容はありません。");
  return response;
}

async function write() {
  const entries = [...waiting];
  waiting.clear();
  const cache = await caches.open(cacheName());
  for (const [url, {response, requestedAt}] of entries) {
    const body = await response.text();
    const key = keyOf(url);
    // 別のタブが、後から始めた読み取りの新しい応答を先に控えていることがある。 pyfltr: allow-comment(判断の理由)
    const newer = Number((await cache.match(key))?.headers.get(KEPT_AT)) > requestedAt;
    if (forgotten) return;
    if (newer || INCOMPLETE.test(body)) continue;
    await cache.put(key, new Response(body, {headers: {"Content-Type": "application/json", [KEPT_AT]: String(requestedAt)}}));
  }
  if (forgotten) await caches.delete(cacheName());
  else if (!pruned) await prune(cache);
}

async function prune(cache) {
  pruned = true;
  const kept = [];
  for (const request of await cache.keys()) {
    const at = Number((await cache.match(request))?.headers.get(KEPT_AT));
    if (at) kept.push({request, at});
  }
  kept.sort((first, second) => second.at - first.at);
  await Promise.all(kept.filter(({at}, index) => index >= KEEP_COUNT || Date.now() - at >= KEEP_MS)
    .map(({request}) => cache.delete(request)));
}

// 容量不足などで控えられなくても、画面はサーバーの応答で動くため、失敗は知らせない。 pyfltr: allow-comment(判断の理由)
async function writeNow() {
  await write().catch(() => {});
}

async function writeRepeatedly() {
  if (writing) return;
  writing = true;
  while (waiting.size) {
    await writeNow();
    await new Promise(resolve => setTimeout(resolve, WRITE_INTERVAL_MS));
  }
  writing = false;
}

export function keepResponse(url, response, requestedAt = Date.now()) {
  if (!globalThis.caches || forgotten || !isOpeningRead(url)) return;
  waiting.set(url, {response, requestedAt});
  void writeRepeatedly();
}

function stopKeeping() {
  forgotten = true;
  waiting.clear();
}

// ほかのタブが、消した後に届いた応答を控え直すのを止める。 pyfltr: allow-comment(判断の理由)
const forgetting = typeof BroadcastChannel === "function" ? new BroadcastChannel("atk-kept-forget") : null;
forgetting?.addEventListener("message", ({data}) => { if (data === cacheName()) stopKeeping(); });

export async function forgetKept() {
  stopKeeping();
  forgetting?.postMessage(cacheName());
  await globalThis.caches?.delete(cacheName()).catch(() => {});
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible" && waiting.size) void writeNow();
});
