import {BASE_PATH, ENCRYPTED_TRANSPORT, LEAVING_TRANSPORT, STALL_MS} from "./common.js";
import {connectionsReady, sendWhenConnected} from "./connection_recovery.js";
import {recoveryDelay, setUpdateError} from "./read_status.js";

const DEFAULT_STALL_MS = 45000;

function stallMs() {
  const value = STALL_MS;
  return Number.isFinite(value) && value > 0 ? value : DEFAULT_STALL_MS;
}

// コメント行のハートビートは`EventSource`がスクリプトへ渡さないため、接続が途中で止まっても検知できない。
// `beforeunload`はbfcacheを無効にするため使わない。 pyfltr: allow-comment(外部制約)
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
  let waiting = false;
  const touch = () => { lastSeen = Date.now(); };
  const broadcast = (name, data = "") => shared?.channel.postMessage([name, data]);

  const screen = {"/api/events": "wi", "/api/review-records/events": "plans", "/api/sessions/events": "sessions"}[path];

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

  function showDisconnect() {
    subscribed = false;
    failures += 1;
    // `EventSource`は応答の状態コードを渡さないため、ログイン切れで閉じられたかを別の取得で確かめる。
    // pyfltr: allow-comment(外部制約)
    void sendWhenConnected((resumed, transportHeaders) => fetch(BASE_PATH + "/static/common.js", {
      method: "HEAD", cache: "no-store", headers: transportHeaders, signal: AbortSignal.any([AbortSignal.timeout(limit), resumed]),
    })).catch(() => {});
    if (screen) setUpdateError(screen, "sse", "更新情報を取得できません。", restart, {settle: true});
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
      if (screen) setUpdateError(screen, "sse");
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
    if (!source || waiting) return;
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
    else if (name === "retry" && source) restart();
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
  document.addEventListener("visibilitychange", resume);
  document.addEventListener("atk-connections-lost", pauseUntilConnected);
  globalThis.addEventListener?.("pagehide", close);
  globalThis.addEventListener?.("pageshow", (event) => { if (event.persisted) start(); });
  return {close, reopen: start};
}
