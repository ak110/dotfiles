self.addEventListener('push', event => {
  let payload;
  try {
    payload = event.data?.json();
  } catch {
  }
  event.waitUntil(self.registration.showNotification(
    typeof payload?.title === 'string' ? payload.title : 'atk serveに新しい確認がある',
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
  event.waitUntil(self.clients.openWindow(target.href));
});
