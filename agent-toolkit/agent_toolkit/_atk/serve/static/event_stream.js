import {BASE_PATH, ENCRYPTED_TRANSPORT, LEAVING_TRANSPORT, SERVE_HOST, STALL_MS} from "./common.js";
import {connectionsReady, sendWhenConnected} from "./connection_recovery.js";
import {pause, recoveryDelay, setUpdateError} from "./read_status.js";

const DEFAULT_STALL_MS = 45000;

// 種類の名前は画面の名前と同じで、サーバーは`<種類>.<通知>`の名前で送る。
// `subscribed`は購読の登録、`failed`はその種類だけの失敗を表し、サーバーが購読し直す。 pyfltr: allow-comment(連動先)
const NOTICES = {wi: ["changed", "sync-error", "sync-ok", "web-push"], plans: ["message"], sessions: ["message"]};
const KINDS = Object.keys(NOTICES);
const EVENT_NAMES = [
  "open", "heartbeat", ...KINDS.flatMap(kind => ["subscribed", "failed", ...NOTICES[kind]].map(name => `${kind}.${name}`)),
];

const handlersOf = new Map();
const subscribed = new Set();
const pressed = new Map();
// `common.js`の値は、この読み込みの時点ではまだ使えないため、最初の購読で決める。 pyfltr: allow-comment(外部制約)
let url;
let limit;
let source = null;
let lastSeen = 0;
let timer = null;
let retryTimer;
let failures = 0;
let shared = null;
let waiting = false;

const broadcast = (name, data = "") => shared?.channel.postMessage([name, data]);

export function connectEvents(kind, handlers) {
  handlersOf.set(kind, handlers);
  if (url) {
    queueMicrotask(() => { if (subscribed.has(kind)) handle(kind, "subscribed", new MessageEvent("subscribed")); });
    return;
  }
  url = `${BASE_PATH}/api/updates`;
  limit = Number.isFinite(STALL_MS) && STALL_MS > 0 ? STALL_MS : DEFAULT_STALL_MS;
  start();
  document.addEventListener("visibilitychange", resume);
  document.addEventListener("atk-connections-lost", pauseUntilConnected);
  // `beforeunload`はbfcacheを無効にするため使わない。 pyfltr: allow-comment(外部制約)
  globalThis.addEventListener?.("pagehide", close);
  globalThis.addEventListener?.("pageshow", (event) => { if (event.persisted) start(); });
}

function handle(kind, name, event) {
  const handlers = handlersOf.get(kind);
  if (!handlers || !Object.hasOwn(handlers, name)) return;
  try {
    handlers[name](event);
  } catch (error) {
    reportError(error);
  }
}

function deliver(name, event) {
  if (name === "error") {
    showDisconnect();
    for (const kind of KINDS) handle(kind, name, event);
    return;
  }
  lastSeen = Date.now();
  if (name === "open") {
    failures = 0;
    subscribed.clear();
    return;
  }
  const [kind, notice] = name.split(".");
  if (notice === "subscribed") {
    subscribed.add(kind);
    setUpdateError(kind, "sse");
    pressed.get(kind)?.finish();
  }
  if (notice === "failed") {
    subscribed.delete(kind);
    showFailure(kind, "サーバーの中で更新情報を取得できません。", `${SERVE_HOST}の「atk serve」のログを確かめてください。`);
  }
  if (notice) handle(kind, notice, event);
}

function showFailure(kind, message, check) {
  setUpdateError(kind, "sse", message, () => retryPressed(kind), {settle: true, check});
  pressed.get(kind)?.fail();
}

// 1回目の失敗はすぐ返ることがあり、押した反応が見えないため、読み取りと同じく次のやり直しまでを1つの操作とする。
// 答えが届かないまま接続を持つタブが止まっても、また押せるように、無通信の上限で終える。 pyfltr: allow-comment(判断の理由)
async function retryPressed(kind) {
  const {promise, resolve} = Promise.withResolvers();
  let failed = false;
  pressed.set(kind, {finish: resolve, fail: () => { if (failed) resolve(); failed = true; }});
  restart();
  await Promise.race([promise, pause(limit)]);
  pressed.delete(kind);
}

function showDisconnect() {
  subscribed.clear();
  failures += 1;
  // `EventSource`は応答の状態コードを渡さないため、ログイン切れで閉じられたかを別の取得で確かめる。
  // pyfltr: allow-comment(外部制約)
  void sendWhenConnected(resumed => fetch(BASE_PATH + "/static/common.js", {
    method: "HEAD", cache: "no-store", signal: AbortSignal.any([AbortSignal.timeout(limit), resumed]),
  })).catch(() => {});
  for (const kind of KINDS) showFailure(kind, "更新情報を取得できません。");
}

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

function pauseUntilConnected() {
  if (waiting || !shared && !source) return;
  waiting = true;
  clearTimeout(retryTimer);
  retryTimer = undefined;
  source?.close();
  void connectionsReady().then(() => {
    waiting = false;
    if (shared || source) restart();
  });
}

async function resume() {
  await connectionsReady();
  if (document.visibilityState !== "visible" || waiting) return;
  if (failures > 0 || source && Date.now() - lastSeen > limit) restart();
}

function disconnected() {
  if (retryTimer !== undefined) return;
  broadcast("error");
  deliver("error", new Event("error"));
  source?.close();
  retryTimer = setTimeout(reconnect, recoveryDelay(failures));
}

function open() {
  source = new EventSource(url);
  lastSeen = Date.now();
  source.addEventListener("error", disconnected);
  for (const name of EVENT_NAMES) {
    source.addEventListener(name, (event) => {
      broadcast(name, event.data ?? "");
      deliver(name, event);
    });
  }
}

// コメント行のハートビートは`EventSource`がスクリプトへ渡さないため、接続が途中で止まっても検知できない。
// pyfltr: allow-comment(外部制約)
function check() {
  if (!source || waiting) return;
  if (source.readyState === EventSource.CLOSED || Date.now() - lastSeen > limit) disconnected();
}

function close() {
  clearTimeout(retryTimer);
  retryTimer = undefined;
  failures = 0;
  subscribed.clear();
  for (const kind of KINDS) {
    setUpdateError(kind, "sse");
    pressed.get(kind)?.finish();
  }
  clearInterval(timer);
  timer = null;
  source?.close();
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
  if (source) {
    if (name === "probe") for (const kind of subscribed) broadcast("available", kind);
    else if (name === "retry") restart();
  }
  else if (name === "unsupported" && shared) {
    close();
    startSource();
  }
  else if (name === "available") {
    if (KINDS.includes(data) && !subscribed.has(data)) deliver(`${data}.subscribed`, new MessageEvent("subscribed"));
  }
  else if (name === "error" || EVENT_NAMES.includes(name)) deliver(name, new MessageEvent(name, {data}));
}

function start() {
  if (source || shared || LEAVING_TRANSPORT) return;
  const locks = globalThis.navigator?.locks;
  if (!globalThis.isSecureContext || !locks || typeof BroadcastChannel !== "function") {
    if (!startWorker()) startSource();
    return;
  }
  const name = `atk serve updates: ${url}`;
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
    const worker = new SharedWorker(`${BASE_PATH}/static/updates_worker.js`);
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
    channel.postMessage(["subscribe", EVENT_NAMES, limit, ENCRYPTED_TRANSPORT]);
    return true;
  } catch {
    return false;
  }
}
