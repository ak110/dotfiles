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

self.addEventListener('pushsubscriptionchange', event => {
  event.waitUntil(registerChangedSubscription(event));
});

self.addEventListener('message', event => {
  if (event.data?.type === 'pytilpack-transport-release-reads') event.ports[0]?.postMessage('received');
  if (event.data?.type === 'atk-skip-waiting') void self.skipWaiting();
  if (event.data?.type !== 'atk-send-timings') return;
  event.waitUntil(postJson(event.data.url, event.data.body));
});

function send(url, init) {
  return self.pytilpackTransport ? self.pytilpackTransport.fetch(url, init) : fetch(url, init);
}

function postJson(url, body) {
  return send(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body});
}

async function registerChangedSubscription(event) {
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
  await postJson(route, JSON.stringify(subscription.toJSON()));
}

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const scope = new URL(self.registration.scope);
  let target = new URL(scope);
  try {
    const candidate = new URL(event.notification.data?.url, scope);
    if (candidate.origin === scope.origin && candidate.pathname.startsWith(scope.pathname)) target = candidate;
  } catch {
  }
  event.waitUntil(openTarget(scope, target));
});

const OPEN_REPLY_TIMEOUT_MS = 2000;

async function openTarget(scope, target) {
  const windows = await self.clients.matchAll({type: 'window', includeUncontrolled: true});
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
