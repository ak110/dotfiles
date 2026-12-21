// 画面を開いたままの端末でも、更新した通知の処理をすぐに使う。  // pyfltr: allow-comment
self.addEventListener('install', () => {
  self.skipWaiting();
});

self.addEventListener('push', event => {
  let payload;
  try {
    payload = event.data?.json();
  } catch {
  }
  event.waitUntil(self.registration.showNotification(
    typeof payload?.title === 'string' ? payload.title : '新規未回答UWI',
    {
      body: typeof payload?.body === 'string' ? payload.body : '',
      data: {url: typeof payload?.url === 'string' ? payload.url : './'}
    }
  ));
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const scope = new URL(self.registration.scope);
  let target = new URL(scope);
  try {
    // 通知が指す画面（WIの詳細やprocess-loop画面）を、購読したatk serveの公開パスの中に限って開く。  // pyfltr: allow-comment
    const candidate = new URL(event.notification.data?.url, scope);
    if (candidate.origin === scope.origin && candidate.pathname.startsWith(scope.pathname)) target = candidate;
  } catch {
  }
  event.waitUntil(openTarget(scope, target));
});

// 開いている画面の応答を待つ上限。応答の処理を持たない旧版の画面が開いていても、新しいウィンドウで開けるようにする。  // pyfltr: allow-comment
const OPEN_REPLY_TIMEOUT_MS = 2000;

async function openTarget(scope, target) {
  const windows = await self.clients.matchAll({type: 'window', includeUncontrolled: true});
  // 前面のウィンドウ、表示中のウィンドウの順に、入力を失わずに対象を開けるウィンドウを探す。  // pyfltr: allow-comment
  const rank = client => client.focused ? 0 : client.visibilityState === 'visible' ? 1 : 2;
  const candidates = windows.filter(client => client.url.startsWith(scope.href)).sort((a, b) => rank(a) - rank(b));
  for (const client of candidates) {
    if (await openIn(client, target)) {
      await client.focus();
      return;
    }
  }
  await self.clients.openWindow(target.href);
}

function openIn(client, target) {
  return new Promise(resolve => {
    const channel = new MessageChannel();
    const timer = setTimeout(() => resolve(false), OPEN_REPLY_TIMEOUT_MS);
    channel.port1.onmessage = event => {
      clearTimeout(timer);
      resolve(event.data?.opened === true);
    };
    client.postMessage({type: 'atk-open-notification-target', url: target.href}, [channel.port2]);
  });
}
