"use strict";
// 画面の雛形とスクリプトを端末に控え、開いた時はサーバーの応答を待たずに出す。新しいものは裏で取る。
// 控えを使えない時は、このファイルの後に読み込む暗号化した通信の処理（pytilpack）か、ふつうの通信へ渡す。
// pyfltr: allow-comment(判断の理由)
(() => {
  const scope = new URL(self.registration.scope).pathname;
  const cacheName = `atk-kept:${scope}`;
  const shellUrl = `${scope}api/shell`;
  // 並びは`shell_routes.py`の`PAGES`と合わせる。 pyfltr: allow-comment(連動先)
  const pages = new Set(['', 'plans', 'wi-processing-lists', 'process-loop', 'agents', 'sessions', 'usage', 'settings']);
  // 開いた後に控えが新しくなっても、読み込みの途中の画面へは、雛形と同じ時のスクリプトを渡す。
  // pyfltr: allow-comment(判断の理由)
  const served = new Map();
  const SERVED_LIMIT = 20;
  const STORAGE_WAIT_MS = 2000;
  const KEPT_AT = 'X-Atk-Kept-At';
  const KEEP_MS = 7 * 24 * 60 * 60_000;
  const KEEP_COUNT = 60;
  // 詳細は1件が大きく、開き直しで要るのは直前に開いていたものだけである。 pyfltr: allow-comment(判断の理由)
  const KEEP_DETAIL_COUNT = 5;
  const isDetail = url => /\/api\/(?:sessions\/detail|review-records\/file)$/.test(new URL(url).pathname);
  const passed = new WeakSet();
  let refreshing = null;
  let leavesNext = false;
  let forgottenAt = 0;
  let storing = Promise.resolve();
  let pruned = false;

  function forget() {
    forgottenAt = Date.now();
    return caches.delete(cacheName);
  }

  async function keep(entries) {
    const cache = await caches.open(cacheName);
    for (const {key, body, at} of entries) {
      // 別のタブが、後から始めた読み取りの新しい応答を先に控えていることがある。 pyfltr: allow-comment(判断の理由)
      if (Number((await cache.match(key))?.headers.get(KEPT_AT)) > at) continue;
      await cache.put(key, new Response(body, {headers: {'Content-Type': 'application/json', [KEPT_AT]: String(at)}}));
      if (isDetail(key)) pruned = false;
    }
    if (!pruned) await prune(cache);
    // ログアウトの前に読んだ内容は、ほかのタブから後で届くことがある。 pyfltr: allow-comment(判断の理由)
    if (entries.some(({at}) => at <= forgottenAt)) await caches.delete(cacheName);
  }

  async function prune(cache) {
    pruned = true;
    const kept = [];
    for (const request of await cache.keys()) {
      const at = Number((await cache.match(request))?.headers.get(KEPT_AT));
      if (at) kept.push({request, at});
    }
    kept.sort((first, second) => second.at - first.at);
    const details = kept.filter(({request}) => isDetail(request.url));
    const others = kept.filter(({request}) => !isDetail(request.url));
    const recent = [...details.slice(0, KEEP_DETAIL_COUNT), ...others.slice(0, KEEP_COUNT)];
    await Promise.all(kept.filter(entry => !recent.includes(entry) || Date.now() - entry.at >= KEEP_MS)
      .map(({request}) => cache.delete(request)));
  }

  function send(url) {
    const init = {cache: 'no-store'};
    return self.pytilpackTransport ? self.pytilpackTransport.fetch(url, init) : fetch(url, init);
  }

  async function readShell() {
    try {
      const response = await caches.match(shellUrl, {cacheName});
      const shell = response ? await response.json() : null;
      // 暗号化の有無が今と違う控えを出すと、画面がこのService Workerを外して読み直し、入れ直しと繰り返しになる。
      // pyfltr: allow-comment(判断の理由)
      return shell?.bootstrap.encrypted_transport === Boolean(self.pytilpackTransport) ? shell : null;
    } catch {
      return null;
    }
  }

  async function fetchShell() {
    const startedAt = Date.now();
    const kept = await readShell();
    const response = await send(kept ? `${shellUrl}?have=${kept.version}` : shellUrl);
    // 401・403・404は、ログインの期限切れ、暗号化の設定の変更、この応答のないバージョンへ戻したことを表し、控えのままでは動かない。
    // pyfltr: allow-comment(判断の理由)
    if ([401, 403, 404].includes(response.status)) {
      await caches.delete(cacheName);
      return null;
    }
    if (!response.ok) return kept?.bootstrap;
    const shell = await response.json();
    if (shell.version === kept?.version) return kept.bootstrap;
    shell.policy = response.headers.get('content-security-policy');
    await (await caches.open(cacheName)).put(shellUrl, new Response(JSON.stringify(shell)));
    // ログアウトの前に始めた取得は、画面が控えを消した後に終わることがある。 pyfltr: allow-comment(判断の理由)
    if (startedAt <= forgottenAt) {
      await caches.delete(cacheName);
      return null;
    }
    return shell.bootstrap;
  }

  function refresh() {
    refreshing ??= fetchShell().then(async bootstrap => {
      if (bootstrap === undefined) return;
      for (const client of await self.clients.matchAll({type: 'window', includeUncontrolled: true})) {
        client.postMessage({type: 'atk-shell', scope, bootstrap});
      }
    }).catch(() => {}).finally(() => { refreshing = null; });
    return refreshing;
  }

  function passOn(event) {
    let answer;
    const relayed = Object.assign(new Event('fetch'), {
      request: event.request, clientId: event.clientId, resultingClientId: event.resultingClientId,
      respondWith: response => { answer = response; }, waitUntil: work => event.waitUntil(work),
    });
    passed.add(relayed);
    self.dispatchEvent(relayed);
    return answer ?? openPlain(event.request);
  }

  // 暗号化を有効にしたサーバーは、Service Workerが送った要求を画面を開く要求と見分けられず、403で断る。
  // ブラウザーが直接開き直すと、暗号化した通信の準備のページが届く。 pyfltr: allow-comment(外部制約)
  async function openPlain(request) {
    const response = await fetch(request);
    if (response.status !== 403) return response;
    leavesNext = true;
    return new Response('<!doctype html><title>atk serve</title><script>location.reload()</script>', {
      headers: {'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store'},
    });
  }

  async function openPage(event, page) {
    // 保存領域が応答しない時も画面を開けるように、待つ時間を限る。 pyfltr: allow-comment(判断の理由)
    const shell = await Promise.race([readShell(), new Promise(resolve => { setTimeout(resolve, STORAGE_WAIT_MS); })]);
    event.waitUntil(refresh());
    if (!shell) return passOn(event);
    served.set(event.resultingClientId, [...served.values()].find(({version}) => version === shell.version) ?? shell);
    if (served.size > SERVED_LIMIT) served.delete(served.keys().next().value);
    const screen = shell.pages[page];
    const html = shell.html.replaceAll('__INITIAL_SCREEN__', () => screen)
      .replace(/__([A-Z_]+)_HIDDEN__/g, (_, name) => name === screen.toUpperCase().replaceAll('-', '_') ? '' : 'hidden')
      .replace('<html ', '<html data-kept ');
    const headers = {'Content-Type': 'text/html; charset=utf-8', 'Referrer-Policy': 'strict-origin'};
    if (shell.policy) headers['Content-Security-Policy'] = shell.policy;
    return new Response(html, {headers});
  }

  self.addEventListener('fetch', event => {
    const {request} = event;
    if (passed.has(event) || request.method !== 'GET') return;
    const url = new URL(request.url);
    if (url.origin !== self.location.origin || !url.pathname.startsWith(scope)) return;
    const name = url.pathname.slice(scope.length);
    const file = served.get(event.clientId)?.files[name];
    if (request.mode === 'navigate' ? !pages.has(name) : !file) return;
    if (request.mode === 'navigate' && leavesNext) {
      leavesNext = false;
      return;
    }
    event.stopImmediatePropagation();
    event.respondWith(file ? new Response(file.body, {headers: {'Content-Type': file.type}}) : openPage(event, name));
  });

  self.addEventListener('message', event => {
    if (event.data?.type === 'atk-shell-refresh') event.waitUntil(refresh());
    if (event.data?.type === 'atk-keep') {
      storing = storing.then(() => keep(event.data.entries)).catch(() => {});
      event.waitUntil(storing);
    }
    if (event.data?.type === 'atk-claim') event.waitUntil(self.clients.claim());
    if (event.data?.type === 'atk-forget') event.waitUntil(forget());
  });
})();
