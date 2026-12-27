import {BASE_PATH, SERVE_HOST} from "./common.js";

// 各画面が最初に出す読み取り。設定の応答は、古い値のまま保存するおそれがあるため控えない。
// pyfltr: allow-comment(判断の理由)
const OPENING_READS = /^\/api\/(?:entries|repos|branches|review-records\/(?:files|root-info|root-status|host-status)|process-loop\/(?:status|reports|directives|repositories|transcript)|agents\/(?:hosts|list)|sessions\/list|usage)$/;
const DETAIL_READS = /^\/api\/(?:sessions\/detail|review-records\/file)$/;
const KEEP_MS = 7 * 24 * 60 * 60_000;
const WRITE_INTERVAL_MS = 5000;
const STORAGE_WAIT_MS = 2000;
const KEPT_AT = "X-Atk-Kept-At";

const waiting = new Map();
let writing = false;
let forgotten = false;

// 応答の途中で、サーバーがまだ集めていない値。控えると、次に開いた時に前回の内容を出せない。
// pyfltr: allow-comment(判断の理由)
const INCOMPLETE = /"pending": ?true|"state": ?"reading"/;

const cacheName = () => `atk-kept:${BASE_PATH}/`;

function pathOf(url) {
  return new URL(url, location.href).pathname.slice(BASE_PATH.length);
}

function isOpeningRead(url) {
  return DETAIL_READS.test(pathOf(url)) || (OPENING_READS.test(pathOf(url)) && !/[?&](?:before|after)=/.test(url));
}

// 同じ`localhost`のURLが、つなぎ先の違う別のホストを指すことがある。 pyfltr: allow-comment(判断の理由)
function keyOf(url) {
  const key = new URL(url, location.href);
  key.searchParams.set("atk-kept-host", SERVE_HOST);
  return key.href;
}

// 保存領域が応答しない時も、サーバーの応答の表示とログアウトの後の読み直しへ進む。 pyfltr: allow-comment(判断の理由)
function answered(storage) {
  return Promise.race([storage, new Promise(resolve => { setTimeout(resolve, STORAGE_WAIT_MS); })]);
}

export async function keptResponse(url) {
  const response = await answered(caches.match(keyOf(url), {cacheName: cacheName()}));
  if (!response || Date.now() - Number(response.headers.get(KEPT_AT)) >= KEEP_MS) throw new Error("前回の内容はありません。");
  return response;
}

// 同じサーバーの`/`で開いた別の`atk serve`のService Workerへ渡すと、控えが別の画面のものになる。
// pyfltr: allow-comment(判断の理由)
async function keeper() {
  const scope = `${BASE_PATH}/`;
  const registration = await navigator.serviceWorker?.getRegistration(scope);
  return registration && new URL(registration.scope).pathname === scope ? registration.active : null;
}

// 画面が書いている最中にタブを閉じると、Chromiumの保存領域がブラウザー全体で応答しなくなり、次に開く画面が出ない。
// タブより長く動くService Workerに書かせる。 pyfltr: allow-comment(外部制約)
async function write() {
  await navigator.serviceWorker.ready;
  const worker = await keeper();
  if (!worker) return;
  const taken = [...waiting];
  waiting.clear();
  const entries = await Promise.all(taken.map(async ([url, {response, requestedAt}]) =>
    ({key: keyOf(url), body: await response.text(), at: requestedAt})));
  if (!forgotten) worker.postMessage({type: "atk-keep", entries: entries.filter(({body}) => !INCOMPLETE.test(body))});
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
  if (!globalThis.caches || !navigator.serviceWorker || forgotten || !isOpeningRead(url)) return;
  waiting.set(url, {response, requestedAt});
  void writeRepeatedly();
}

function stopKeeping() {
  forgotten = true;
  waiting.clear();
}

// 別のタブが消してから知らせが届くまでの間に控えた分も消す。 pyfltr: allow-comment(判断の理由)
const forgetting = typeof BroadcastChannel === "function" ? new BroadcastChannel("atk-kept-forget") : null;
forgetting?.addEventListener("message", ({data}) => { if (data === cacheName()) void drop(); });

async function drop() {
  stopKeeping();
  (await keeper().catch(() => null))?.postMessage({type: "atk-forget"});
  await answered(globalThis.caches?.delete(cacheName()).catch(() => {}));
}

export async function forgetKept() {
  forgetting?.postMessage(cacheName());
  await drop();
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible" && waiting.size) void writeNow();
});
