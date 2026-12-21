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

// 購読の更新・失効を知らせるブラウザーでは、画面を開かなくても新しい宛先をatk serveへ登録する。  // pyfltr: allow-comment
// 知らせないブラウザーと登録に失敗した時は、今までどおりWI画面で購読し直す。  // pyfltr: allow-comment
self.addEventListener('pushsubscriptionchange', event => {
  event.waitUntil(registerChangedSubscription(event));
});

async function registerChangedSubscription(event) {
  // 暗号化した通信では、Service Worker自身の要求も暗号化して送る（平文の要求はサーバーが拒否する）。  // pyfltr: allow-comment
  const send = self.pytilpackTransport ? self.pytilpackTransport.fetch.bind(self.pytilpackTransport) : fetch;
  const route = new URL('api/web-push', self.registration.scope);
  let subscription = event.newSubscription;
  if (!subscription) {
    let options = event.oldSubscription?.options;
    if (!options?.applicationServerKey) {
      const response = await send(route, {cache: 'no-store'});
      options = {userVisibleOnly: true, applicationServerKey: (await response.json()).public_key};
    }
    subscription = await self.registration.pushManager.subscribe(options);
  }
  await send(route, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(subscription.toJSON())
  });
}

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
