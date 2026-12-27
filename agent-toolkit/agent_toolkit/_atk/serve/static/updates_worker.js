let shared;

function createStream(eventNames, limit) {
  const clients = new Set();
  const subscribed = new Set();
  const url = new URL("../api/updates", self.location.href);
  let source;
  let retry;
  let lastSeen = 0;
  let failures = 0;
  const broadcast = (name, data = "") => {
    for (const client of clients) client.postMessage([name, data]);
  };

  function disconnect() {
    source?.close();
    source = undefined;
    subscribed.clear();
  }

  function connected() {
    clearTimeout(retry);
    retry = undefined;
    disconnect();
    lastSeen = Date.now();
    const current = new EventSource(url);
    source = current;
    for (const name of eventNames) {
      current.addEventListener(name, event => {
        if (source !== current) return;
        lastSeen = Date.now();
        if (name === "open") failures = 0;
        const [kind, notice] = name.split(".");
        if (notice === "subscribed") subscribed.add(kind);
        if (notice === "failed") subscribed.delete(kind);
        broadcast(name, event.data ?? "");
      });
    }
    current.addEventListener("error", () => {
      if (source === current) unavailable();
    });
  }

  function unavailable() {
    disconnect();
    failures += 1;
    broadcast("error");
    retry = setTimeout(connected, Math.min(30_000, 1500 * 2 ** Math.min(5, failures - 1)));
  }

  const timer = setInterval(() => {
    if (source && Date.now() - lastSeen > limit) unavailable();
  }, Math.max(100, Math.min(5000, limit / 3)));
  connected();
  return {
    attach(port) {
      clients.add(port);
      for (const kind of subscribed) port.postMessage(["available", kind]);
    },
    detach(port) {
      clients.delete(port);
      if (clients.size) return;
      disconnect();
      clearTimeout(retry);
      clearInterval(timer);
      shared = undefined;
    },
    reconnect() {
      failures = 0;
      connected();
    },
  };
}

let reachable;
function checkReachable() {
  reachable ??= fetch(self.location.href, {cache: "no-store"}).then(response => response.ok, () => false).then(ok => {
    if (!ok) reachable = undefined;
    return ok;
  });
  return reachable;
}

self.addEventListener("connect", ({ports: [port]}) => {
  let stream;
  let closed = false;
  function detach() {
    closed = true;
    const active = stream;
    stream = undefined;
    active?.detach(port);
  }
  port.addEventListener("message", ({data: request}) => {
    if (!Array.isArray(request)) return;
    const [action, eventNames, limit, encrypted] = request;
    if (action === "close") {
      detach();
      port.close();
    }
    else if (action === "retry") stream?.reconnect();
    else if (action === "subscribe" && !stream && Array.isArray(eventNames) && Number.isFinite(limit) && limit > 0) {
      if (!encrypted) subscribe(eventNames, limit);
      else void checkReachable().then(ok => {
        if (ok) subscribe(eventNames, limit);
        else if (!closed) port.postMessage(["unsupported", ""]);
      });
    }
  });
  function subscribe(eventNames, limit) {
    if (closed || stream) return;
    shared ??= createStream(eventNames, limit);
    stream = shared;
    stream.attach(port);
  }
  port.addEventListener("close", detach, {once: true});
  port.start();
});
